import datetime as dt
import hashlib
import json
import logging
import math
from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from master.app.models.entities import SchedulingLog, Task, Worker, WorkerGPU, WorkerModelCache, WorkerWebappHeat
from master.app.services.model_metadata_service import ModelMetadataService
from master.app.services.vram_estimator import VramEstimator
from shared.config import get_settings
from shared.monotonic import get_assigned_task_tracker, get_task_timeout_tracker
from shared.timezone import ensure_utc8, now_utc

logger = logging.getLogger("master.task_repository")


class TaskRepository:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.settings = get_settings()
        self.vram_estimator = VramEstimator()

    def create_task(
        self,
        workflow_json: dict,
        webapp_id: str | None,
        webapp_node_info: list[dict] | None,
        input_files: list[dict] | None,
        priority: int,
        client_request_id: str | None,
        submitted_by_user_id: str | None = None,
        submitted_by_username: str | None = None,
        submitted_by_permissions: list[str] | None = None,
        required_vram_mb: int | None = None,
    ) -> tuple[Task, bool]:
        if client_request_id:
            existed = self.get_by_client_request_id(client_request_id)
            if existed is not None:
                return existed, True
        required_models = self._extract_required_models_from_workflow(workflow_json)
        task_spec = self.vram_estimator.estimate(
            workflow_json=workflow_json,
            required_models=required_models,
            user_required_vram_mb=required_vram_mb,
        )
        workflow_signature = hashlib.sha256(
            json.dumps(workflow_json, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        created_at = now_utc()
        task = Task(
            workflow_json=workflow_json,
            webapp_id=webapp_id,
            webapp_node_info=webapp_node_info,
            input_files=input_files,
            submitted_by_user_id=submitted_by_user_id,
            submitted_by_username=submitted_by_username,
            submitted_by_permissions=submitted_by_permissions,
            priority=priority,
            client_request_id=client_request_id,
            required_models=required_models,
            required_vram_mb=task_spec.required_vram_mb,
            estimated_vram_mb=task_spec.estimated_vram_mb,
            vram_estimate_source=task_spec.vram_estimate_source,
            workflow_signature=workflow_signature,
            status="pending",
            created_at=created_at,
        )
        self.db.add(task)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            if client_request_id:
                existed = self.get_by_client_request_id(client_request_id)
                if existed is not None:
                    return existed, True
            raise
        self.db.refresh(task)
        return task, False

    def get_by_client_request_id(self, client_request_id: str) -> Task | None:
        stmt = select(Task).where(Task.client_request_id == client_request_id)
        return self.db.scalar(stmt)

    def get_by_id(self, task_id: int) -> Task | None:
        stmt = select(Task).where(Task.id == task_id)
        return self.db.scalar(stmt)

    def get_running_tasks_by_worker(self, worker_row_id: int) -> list[Task]:
        stmt = (
            select(Task)
            .where(Task.assigned_worker_id == worker_row_id, Task.status.in_(["assigned", "running"]))
            .order_by(Task.id.asc())
        )
        return list(self.db.scalars(stmt))

    def get_cancelling_tasks_by_worker(self, worker_row_id: int) -> list[Task]:
        stmt = (
            select(Task)
            .where(Task.assigned_worker_id == worker_row_id, Task.status == "cancelling")
            .order_by(Task.id.asc())
        )
        return list(self.db.scalars(stmt))

    def list_tasks(
        self,
        page: int,
        page_size: int,
        status: str | None,
        since_days: int | None = None,
        submitted_by_user_id: str | None = None,
    ) -> tuple[list[Task], int]:
        stmt = select(Task)
        count_stmt = select(func.count(Task.id))
        if submitted_by_user_id is not None:
            stmt = stmt.where(Task.submitted_by_user_id == submitted_by_user_id)
            count_stmt = count_stmt.where(Task.submitted_by_user_id == submitted_by_user_id)
        if status:
            stmt = stmt.where(Task.status == status)
            count_stmt = count_stmt.where(Task.status == status)
        if since_days is not None:
            cutoff = now_utc() - timedelta(days=int(since_days))
            stmt = stmt.where(Task.created_at >= cutoff)
            count_stmt = count_stmt.where(Task.created_at >= cutoff)
        stmt = stmt.order_by(Task.id.desc()).offset((page - 1) * page_size).limit(page_size)
        rows = list(self.db.scalars(stmt))
        total = self.db.scalar(count_stmt) or 0
        return rows, int(total)

    def cancel_task(self, task: Task) -> Task:
        if task.status in {"completed", "failed", "cancelled"}:
            return task
        previous_status = task.status
        if task.status == "running":
            task.status = "cancelling"
            task.timeout_at = now_utc() + timedelta(seconds=self.settings.api.CANCEL_GRACE_SEC)
        else:
            task.status = "cancelled"
            task.completed_at = now_utc()
            task.timeout_at = None
        if previous_status == "assigned" and task.status == "cancelled" and task.assigned_worker_id is not None:
            self._decrement_worker_task_count(task.assigned_worker_id)
        self.db.add(task)
        self.db.commit()
        self.db.refresh(task)
        return task

    def delete_task(self, task: Task) -> int:
        task_id = int(task.id)
        self.db.delete(task)
        self.db.commit()
        return task_id

    def assign_next_pending_for_worker(self, worker_row_id: int) -> Task | None:
        if self.db.bind is not None and self.db.bind.dialect.name == "sqlite":
            worker = self.db.get(Worker, worker_row_id)
            if worker is None or worker.current_task_count >= worker.max_concurrency:
                self.db.commit()
                return None
            pending_rows = list(
                self.db.scalars(
                    select(Task)
                    .where(Task.status == "pending")
                    .order_by(Task.priority.desc(), Task.created_at.asc())
                    .limit(100)
                )
            )
            task = None
            best_affinity = -1.0
            for item in pending_rows:
                if self._worker_can_run_task(worker_row_id=worker_row_id, task=item) and self._is_preferred_heat_worker(
                    worker_row_id=worker_row_id,
                    task=item,
                ):
                    affinity = self._cache_affinity_score(worker_row_id=worker_row_id, task=item)
                    if task is None:
                        task = item
                        best_affinity = affinity
                        continue
                    if int(item.priority or 0) > int(task.priority or 0):
                        task = item
                        best_affinity = affinity
                        continue
                    if int(item.priority or 0) == int(task.priority or 0) and affinity > best_affinity:
                        task = item
                        best_affinity = affinity
            if task is None:
                self.db.commit()
                return None
            task.status = "assigned"
            task.assigned_worker_id = worker_row_id
            task.assigned_at = now_utc()
            task.schedule_attempt = int(task.schedule_attempt or 0) + 1
            worker.current_task_count = int(worker.current_task_count or 0) + 1
            self._log_scheduling(
                "info",
                "task_assigned_sqlite",
                task_id=int(task.id),
                worker_row_id=worker_row_id,
                webapp_id=task.webapp_id,
                required_vram_mb=self._normalized_required_vram_mb(task),
                affinity_score=best_affinity,
                decision_reason="worker 满足显存与空闲条件，并命中当前最优 WebApp 亲和性",
            )
            self.db.add(worker)
            self.db.add(task)
            self.db.commit()
            self.db.refresh(task)
            assigned_tracker = get_assigned_task_tracker()
            if assigned_tracker is not None:
                assigned_tracker.assign_task(
                    task_id=task.id,
                    worker_id=worker.worker_id,
                    timeout_sec=int(self.settings.api.ASSIGNED_EXPIRE_SEC),
                )
            return task
        sql = text(
            """
            WITH self_worker AS (
                SELECT id
                FROM workers
                WHERE id = :worker_row_id
                  AND status = 'online'
                  AND current_task_count < max_concurrency
                FOR UPDATE
            ),
            task AS (
                SELECT t.id, t.webapp_id
                FROM tasks t
                LEFT JOIN worker_webapp_heat sh
                  ON sh.worker_id = :worker_row_id
                 AND sh.webapp_id = t.webapp_id
                WHERE t.status = 'pending'
                  AND EXISTS (SELECT 1 FROM self_worker)
                  AND (
                    t.webapp_id IS NULL
                    OR EXISTS (
                        SELECT 1
                        FROM worker_gpus sg
                        WHERE sg.worker_id = :worker_row_id
                          AND COALESCE(sg.total_memory_mb, 0) > 0
                          AND COALESCE(sg.updated_at, sg.normal_since, sg.overload_since) IS NOT NULL
                          AND COALESCE(sg.updated_at, sg.normal_since, sg.overload_since) >= :stale_after
                          AND sg.is_normal IS TRUE
                    )
                  )
                  AND (
                    t.webapp_id IS NULL
                    OR NOT EXISTS (
                        SELECT 1
                        FROM workers ow
                        LEFT JOIN worker_webapp_heat oh
                          ON oh.worker_id = ow.id
                         AND oh.webapp_id = t.webapp_id
                        WHERE ow.status = 'online'
                          AND ow.current_task_count < ow.max_concurrency
                          AND ow.id <> :worker_row_id
                          AND EXISTS (
                            SELECT 1
                            FROM worker_gpus og
                            WHERE og.worker_id = ow.id
                              AND COALESCE(og.total_memory_mb, 0) > 0
                              AND COALESCE(og.updated_at, og.normal_since, og.overload_since) IS NOT NULL
                              AND COALESCE(og.updated_at, og.normal_since, og.overload_since) >= :stale_after
                              AND og.is_normal IS TRUE
                          )
                          AND (
                            (
                                COALESCE(oh.heat_score, 0) > 0
                                OR oh.last_run_at IS NOT NULL
                                OR COALESCE(sh.heat_score, 0) > 0
                                OR sh.last_run_at IS NOT NULL
                            )
                            AND (
                                COALESCE(oh.heat_score, 0) > COALESCE(sh.heat_score, 0)
                                OR (
                                    COALESCE(oh.heat_score, 0) = COALESCE(sh.heat_score, 0)
                                    AND COALESCE(oh.last_run_at, TIMESTAMP '1970-01-01')
                                        > COALESCE(sh.last_run_at, TIMESTAMP '1970-01-01')
                                )
                            )
                          )
                    )
                  )
                ORDER BY t.priority DESC, COALESCE(sh.heat_score, 0) DESC, t.created_at ASC
                LIMIT 1
                FOR UPDATE OF t SKIP LOCKED
            ),
            assign_task AS (
                UPDATE tasks
                SET status = 'assigned',
                    assigned_worker_id = :worker_row_id,
                    assigned_at = :now,
                    schedule_attempt = COALESCE(schedule_attempt, 0) + 1
                WHERE id IN (SELECT id FROM task)
                RETURNING id, webapp_id
            ),
            inc_worker AS (
                UPDATE workers
                SET current_task_count = current_task_count + 1,
                    updated_at = :now
                WHERE id IN (SELECT id FROM self_worker)
                    AND EXISTS (SELECT 1 FROM assign_task)
                RETURNING id
            )
            SELECT a.id AS task_id
            FROM assign_task a
            JOIN inc_worker w ON TRUE
            """
        )
        row = self.db.execute(
            sql,
            {
                "worker_row_id": worker_row_id,
                "now": now_utc(),
                "normal_before": now_utc() - timedelta(seconds=int(self.settings.scheduling.GPU_NORMAL_SUSTAINED_SEC)),
                "stale_after": now_utc() - timedelta(seconds=int(self.settings.scheduling.GPU_STATE_STALE_SEC)),
            },
        ).fetchone()
        if row is None:
            self.db.rollback()
            return None
        task = self.get_by_id(int(row.task_id))
        if task is not None:
            self._log_scheduling(
                "info",
                "task_assigned",
                task_id=int(task.id),
                worker_row_id=worker_row_id,
                webapp_id=task.webapp_id,
                required_vram_mb=self._normalized_required_vram_mb(task),
                decision_reason="worker 存在在线且状态正常的 GPU，并完成任务分配",
            )
            assigned_tracker = get_assigned_task_tracker()
            if assigned_tracker is not None and task.assigned_worker_id is not None:
                worker = self.get_worker_row_by_id(int(task.assigned_worker_id))
                if worker is not None:
                    assigned_tracker.assign_task(
                        task_id=task.id,
                        worker_id=worker.worker_id,
                        timeout_sec=int(self.settings.api.ASSIGNED_EXPIRE_SEC),
                    )
        self.db.commit()
        return task

    def _extract_required_models_from_workflow(self, workflow_json: dict) -> list[str]:
        model_service = ModelMetadataService(self.db)
        return model_service.resolve_required_models(workflow_json)

    def _cache_affinity_score(self, worker_row_id: int, task: Task) -> float:
        raw = task.required_models
        if isinstance(raw, str):
            try:
                decoded = json.loads(raw)
            except Exception:
                decoded = raw
            if isinstance(decoded, list):
                required = {str(item).strip() for item in decoded if str(item).strip()}
            else:
                required = {str(decoded).strip()} if str(decoded).strip() else set()
        elif isinstance(raw, list):
            required = {str(item).strip() for item in raw if str(item).strip()}
        else:
            required = set()
        if not required:
            return 0.0
        stale_sec = int(self.settings.scheduling.CACHE_STATE_STALE_SEC)
        threshold = now_utc() - timedelta(seconds=stale_sec)
        rows = list(
            self.db.scalars(
                select(WorkerModelCache).where(
                    WorkerModelCache.worker_id == worker_row_id,
                    WorkerModelCache.status.in_(["ready", "hit"]),
                )
            )
        )
        cached = set()
        for item in rows:
            if not item.model_key:
                continue
            item_updated = item.updated_at
            if item_updated is not None:
                if item_updated.tzinfo is None:
                    item_updated = item_updated.replace(tzinfo=dt.timezone.utc)
                if item_updated < threshold:
                    continue
            cached.add(str(item.model_key))
        if not cached:
            return 0.0
        ratio = len(required.intersection(cached)) / len(required)
        return ratio * float(self.settings.scheduling.CACHE_AFFINITY_WEIGHT)

    def active_task_count_for_worker(self, worker_row_id: int) -> int:
        sql = select(func.count(Task.id)).where(
            Task.assigned_worker_id == worker_row_id,
            Task.status.in_(["assigned", "running", "cancelling"]),
        )
        return int(self.db.scalar(sql) or 0)

    def scheduler_health_snapshot(
        self,
        *,
        task_id_limit: int = 10,
        worker_id_limit: int = 10,
    ) -> dict:
        now = now_utc()
        stale_after = now - timedelta(seconds=int(self.settings.scheduling.GPU_STATE_STALE_SEC))
        pending_rows = list(
            self.db.execute(
                select(Task.id, Task.created_at)
                .where(Task.status == "pending")
                .order_by(Task.created_at.asc(), Task.id.asc())
                .limit(5000)
            ).all()
        )
        pending_wait_seconds: list[float] = []
        pending_task_ids: list[int] = []
        for row in pending_rows:
            task_id = int(row.id)
            created_at = ensure_utc8(row.created_at) or now
            pending_wait_seconds.append(max(0.0, (now - created_at).total_seconds()))
            if len(pending_task_ids) < max(1, int(task_id_limit)):
                pending_task_ids.append(task_id)
        queue_wait_p99_seconds = 0.0
        if pending_wait_seconds:
            ordered = sorted(pending_wait_seconds)
            rank = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * 0.99) - 1))
            queue_wait_p99_seconds = float(ordered[rank])
        available_workers = list(
            self.db.execute(
                select(Worker.id, Worker.worker_id)
                .where(
                    Worker.status == "online",
                    Worker.current_task_count < Worker.max_concurrency,
                )
                .order_by(Worker.id.asc())
            ).all()
        )
        available_worker_by_row_id = {
            int(row.id): str(row.worker_id)
            for row in available_workers
            if str(row.worker_id or "").strip()
        }
        dispatchable_worker_row_ids: list[int] = []
        if available_worker_by_row_id:
            gpu_rows = list(
                self.db.scalars(
                    select(WorkerGPU).where(
                        WorkerGPU.worker_id.in_(list(available_worker_by_row_id.keys())),
                        WorkerGPU.is_normal.is_(True),
                        WorkerGPU.total_memory_mb > 0,
                        func.coalesce(
                            WorkerGPU.updated_at,
                            WorkerGPU.normal_since,
                            WorkerGPU.overload_since,
                        )
                        >= stale_after,
                    )
                )
            )
            dispatchable_worker_row_ids = sorted({int(item.worker_id) for item in gpu_rows})
        available_worker_ids: list[str] = []
        for row_id in dispatchable_worker_row_ids:
            worker_id = available_worker_by_row_id.get(row_id)
            if worker_id:
                available_worker_ids.append(worker_id)
                if len(available_worker_ids) >= max(1, int(worker_id_limit)):
                    break
        return {
            "pending_count": len(pending_wait_seconds),
            "pending_task_ids": pending_task_ids,
            "available_worker_count": len(dispatchable_worker_row_ids),
            "available_worker_ids": available_worker_ids,
            "queue_wait_p99_seconds": queue_wait_p99_seconds,
            "oldest_pending_wait_seconds": max(pending_wait_seconds) if pending_wait_seconds else 0.0,
            "snapshot_at": now,
        }

    def log_scheduler_stall_alert(self, snapshot: dict, stall_duration_seconds: float) -> None:
        pending_task_ids = [
            int(item)
            for item in list(snapshot.get("pending_task_ids") or [])
            if isinstance(item, (int, float, str)) and int(item) > 0
        ]
        available_worker_ids = [
            str(item).strip() for item in list(snapshot.get("available_worker_ids") or []) if str(item).strip()
        ]
        worker_row_id = None
        if available_worker_ids:
            worker_row = self.db.scalar(
                select(Worker).where(Worker.worker_id == available_worker_ids[0]).limit(1)
            )
            if worker_row is not None:
                worker_row_id = int(worker_row.id)
        self._log_scheduling(
            "warning",
            "scheduler_stall_alert",
            task_id=pending_task_ids[0] if pending_task_ids else None,
            worker_row_id=worker_row_id,
            decision_reason=(
                f"queue_non_empty_with_available_worker_for_{int(max(0.0, stall_duration_seconds))}s"
            ),
            stall_duration_seconds=float(max(0.0, stall_duration_seconds)),
            pending_count=int(snapshot.get("pending_count") or 0),
            available_worker_count=int(snapshot.get("available_worker_count") or 0),
            pending_task_ids=pending_task_ids,
            available_worker_ids=available_worker_ids,
            queue_wait_p99_seconds=float(snapshot.get("queue_wait_p99_seconds") or 0.0),
        )

    def update_report(
        self,
        task: Task,
        status: str,
        outputs: list[dict] | None,
        error_code: str | None,
        error_message: str | None,
        node_errors: dict | None,
        progress: int | None,
        task_exec_timeout_sec: int,
        remote_task_id: str | None = None,
    ) -> Task:
        terminal = {"completed", "failed", "cancelled"}
        previous_status = task.status
        if previous_status in terminal and status != previous_status:
            return task
        task.status = status
        tracker = get_task_timeout_tracker()
        assigned_tracker = get_assigned_task_tracker()
        if previous_status == "assigned" and status == "running" and task.started_at is None:
            task.started_at = now_utc()
            task.timeout_at = now_utc() + timedelta(seconds=task_exec_timeout_sec)
            if remote_task_id is not None:
                task.remote_task_id = remote_task_id
            if tracker is not None and task.assigned_worker_id is not None:
                worker = self.get_worker_row_by_id(int(task.assigned_worker_id))
                if worker is not None:
                    tracker.start_task(
                        task_id=task.id,
                        worker_id=worker.worker_id,
                        timeout_sec=task_exec_timeout_sec,
                    )
            if assigned_tracker is not None:
                assigned_tracker.start_task(task.id)
        if status in terminal:
            task.completed_at = now_utc()
            if tracker is not None:
                tracker.complete_task(task.id)
            if assigned_tracker is not None:
                assigned_tracker.complete_task(task.id)
        if outputs is not None:
            task.outputs = outputs
        task.error_code = error_code
        task.error_message = error_message
        if node_errors is not None:
            task.node_errors = node_errors
        if progress is not None:
            next_progress = max(0, min(100, int(progress)))
            if task.progress is None or next_progress >= int(task.progress):
                task.progress = next_progress
                task.last_progress_at = now_utc()
        if status == "completed":
            task.progress = 100
            task.last_progress_at = now_utc()
            if task.assigned_worker_id is not None and task.webapp_id:
                self._record_webapp_heat(
                    worker_row_id=int(task.assigned_worker_id),
                    webapp_id=str(task.webapp_id),
                )
        if previous_status not in terminal and status in terminal and task.assigned_worker_id is not None:
            self._decrement_worker_task_count(task.assigned_worker_id)
            task.timeout_at = None
        self.db.add(task)
        self.db.commit()
        self.db.refresh(task)
        return task

    def recover_offline_tasks(self, batch_size: int) -> int:
        sql = (
            select(Task)
            .join(Worker, Worker.id == Task.assigned_worker_id)
            .where(Task.status.in_(["assigned", "running", "cancelling"]), Worker.status == "offline")
            .order_by(Task.assigned_at.asc().nullsfirst(), Task.id.asc())
            .limit(batch_size)
        )
        rows = list(self.db.scalars(sql))
        for task in rows:
            self._recover_task_with_retry(
                task,
                requeue_error_code="WORKER_OFFLINE_REQUEUE",
                fail_error_code="WORKER_OFFLINE_MAX_RETRIES",
            )
        if rows:
            self.db.commit()
        return len(rows)

    def recover_stuck_assigned_tasks(self, assigned_expire_sec: int, batch_size: int) -> int:
        assigned_tracker = get_assigned_task_tracker()
        threshold = now_utc() - timedelta(seconds=assigned_expire_sec)
        sql = (
            select(Task)
            .where(Task.status == "assigned", Task.assigned_at.is_not(None), Task.assigned_at < threshold)
            .order_by(Task.assigned_at.asc(), Task.id.asc())
            .limit(batch_size)
        )
        rows = list(self.db.scalars(sql))
        filtered_rows = []
        for task in rows:
            if assigned_tracker is not None:
                if assigned_tracker.is_timeout(task.id):
                    filtered_rows.append(task)
            else:
                filtered_rows.append(task)
        for task in filtered_rows:
            self._recover_task_with_retry(
                task,
                requeue_error_code="ASSIGNED_EXPIRED_REQUEUE",
                fail_error_code="ASSIGNED_EXPIRED_MAX_RETRIES",
            )
            if assigned_tracker is not None:
                assigned_tracker.complete_task(task.id)
        if filtered_rows:
            self.db.commit()
        return len(filtered_rows)

    def recover_timeout_running_tasks(self, batch_size: int) -> int:
        tracker = get_task_timeout_tracker()
        now = now_utc()
        sql = (
            select(Task)
            .where(Task.status == "running", Task.timeout_at.is_not(None), Task.timeout_at < now)
            .order_by(Task.timeout_at.asc(), Task.id.asc())
            .limit(batch_size)
        )
        rows = list(self.db.scalars(sql))
        filtered_rows = []
        for task in rows:
            if tracker is not None:
                if tracker.is_timeout(task.id):
                    filtered_rows.append(task)
            else:
                filtered_rows.append(task)
        for task in filtered_rows:
            self._recover_task_with_retry(
                task,
                requeue_error_code="TASK_TIMEOUT_REQUEUE",
                fail_error_code="TASK_TIMEOUT",
            )
            if tracker is not None:
                tracker.complete_task(task.id)
        if filtered_rows:
            self.db.commit()
        return len(filtered_rows)

    def recover_stuck_cancelling_tasks(self, batch_size: int) -> int:
        tracker = get_task_timeout_tracker()
        now = now_utc()
        sql = (
            select(Task)
            .where(Task.status == "cancelling", Task.timeout_at.is_not(None), Task.timeout_at < now)
            .order_by(Task.timeout_at.asc(), Task.id.asc())
            .limit(batch_size)
        )
        rows = list(self.db.scalars(sql))
        for task in rows:
            assigned_worker_id = task.assigned_worker_id
            task.status = "cancelled"
            task.completed_at = now_utc()
            task.timeout_at = None
            task.error_code = "CANCEL_GRACE_EXCEEDED"
            task.error_message = None
            if assigned_worker_id is not None:
                self._decrement_worker_task_count(int(assigned_worker_id))
            self.db.add(task)
            if tracker is not None:
                tracker.complete_task(task.id)
        if rows:
            self.db.commit()
        return len(rows)

    def get_worker_row(self, worker_id: str) -> Worker | None:
        stmt = select(Worker).where(Worker.worker_id == worker_id)
        return self.db.scalar(stmt)

    def get_worker_row_by_id(self, worker_row_id: int) -> Worker | None:
        stmt = select(Worker).where(Worker.id == worker_row_id)
        return self.db.scalar(stmt)

    def list_running_tasks_with_timeout(self) -> list[dict]:
        sql = (
            select(Task)
            .where(Task.status == "running", Task.timeout_at.is_not(None), Task.started_at.is_not(None))
        )
        rows = list(self.db.scalars(sql))
        result = []
        for task in rows:
            if task.assigned_worker_id is None:
                continue
            worker = self.get_worker_row_by_id(int(task.assigned_worker_id))
            if worker is None:
                continue
            result.append({
                "task_id": task.id,
                "worker_id": worker.worker_id,
                "started_at": task.started_at,
                "timeout_at": task.timeout_at,
                "status": task.status,
            })
        return result

    def list_assigned_tasks(self) -> list[dict]:
        sql = (
            select(Task)
            .where(Task.status == "assigned", Task.assigned_at.is_not(None))
        )
        rows = list(self.db.scalars(sql))
        result = []
        for task in rows:
            if task.assigned_worker_id is None:
                continue
            worker = self.get_worker_row_by_id(int(task.assigned_worker_id))
            if worker is None:
                continue
            result.append({
                "task_id": task.id,
                "worker_id": worker.worker_id,
                "assigned_at": task.assigned_at,
                "status": task.status,
            })
        return result

    def _decrement_worker_task_count(self, worker_row_id: int) -> None:
        self.db.execute(
            text(
                """
                UPDATE workers
                SET current_task_count = CASE
                    WHEN current_task_count > 0 THEN current_task_count - 1
                    ELSE 0
                END,
                updated_at = :updated_at
                WHERE id = :worker_row_id
                """
            ),
            {"worker_row_id": worker_row_id, "updated_at": now_utc()},
        )

    def requeue_assigned_task(self, task_id: int, error_code: str, reason: str | None = None) -> bool:
        task = self.get_by_id(task_id)
        if task is None:
            return False
        if task.status != "assigned":
            return False
        assigned_worker_id = task.assigned_worker_id
        task.status = "pending"
        task.assigned_worker_id = None
        task.assigned_at = None
        task.started_at = None
        task.timeout_at = None
        task.error_code = str(error_code or "").strip() or "REQUEUE"
        task.error_message = str(reason or "").strip() or None
        if assigned_worker_id is not None:
            self._decrement_worker_task_count(int(assigned_worker_id))
        self.db.add(task)
        self.db.commit()
        self.db.refresh(task)
        return True

    def _recover_task_with_retry(self, task: Task, requeue_error_code: str, fail_error_code: str) -> None:
        assigned_worker_id = task.assigned_worker_id
        if task.retry_count < task.max_retries:
            task.status = "pending"
            task.retry_count = int(task.retry_count) + 1
            task.error_code = requeue_error_code
            task.error_message = None
            task.assigned_worker_id = None
            task.assigned_at = None
            task.started_at = None
            task.timeout_at = None
        else:
            task.status = "failed"
            task.error_code = fail_error_code
            task.error_message = None
            task.completed_at = now_utc()
            task.timeout_at = None
        if assigned_worker_id is not None:
            self._decrement_worker_task_count(int(assigned_worker_id))
        self.db.add(task)

    def decay_webapp_heat(self, decay_factor: float, min_score: float) -> int:
        if decay_factor <= 0:
            return 0
        result = self.db.execute(
            text(
                """
                UPDATE worker_webapp_heat
                SET heat_score = CASE
                    WHEN heat_score * :decay_factor < :min_score THEN 0
                    ELSE heat_score * :decay_factor
                END,
                updated_at = :updated_at
                WHERE heat_score > 0
                  AND (
                    heat_score * :decay_factor < :min_score
                    OR heat_score * :decay_factor <> heat_score
                  )
                """
            ),
            {
                "decay_factor": float(decay_factor),
                "min_score": float(min_score),
                "updated_at": now_utc(),
            },
        )
        changed = int(result.rowcount or 0)
        if changed > 0:
            self.db.commit()
        return changed

    def _normalized_required_vram_mb(self, task: Task) -> int | None:
        if task.required_vram_mb is None:
            return None
        value = int(task.required_vram_mb or 0)
        return value if value > 0 else None

    def _worker_available_vram_mb(self, worker_row_id: int) -> int | None:
        rows = list(
            self.db.execute(
                select(WorkerGPU.total_memory_mb, WorkerGPU.used_memory_mb).where(WorkerGPU.worker_id == worker_row_id)
            )
        )
        if not rows:
            return None
        return max(max(0, int(row[0] or 0) - int(row[1] or 0)) for row in rows)

    def _worker_has_dispatchable_gpu(self, worker_row_id: int) -> bool:
        rows = list(
            self.db.execute(
                select(
                    WorkerGPU.total_memory_mb,
                    WorkerGPU.is_normal,
                    WorkerGPU.is_overloaded,
                    WorkerGPU.updated_at,
                    WorkerGPU.normal_since,
                    WorkerGPU.overload_since,
                ).where(WorkerGPU.worker_id == worker_row_id)
            )
        )
        if not rows:
            return False
        now = now_utc()
        stale_seconds = int(self.settings.scheduling.GPU_STATE_STALE_SEC)
        has_valid_gpu = False
        for row in rows:
            total_memory_mb = int(row[0] or 0)
            is_normal = bool(row[1])
            is_overloaded = bool(row[2])
            updated_at = ensure_utc8(row[3]) if row[3] is not None else None
            normal_since = ensure_utc8(row[4]) if row[4] is not None else None
            overload_since = ensure_utc8(row[5]) if row[5] is not None else None
            freshness_candidates = [item for item in (updated_at, normal_since, overload_since) if item is not None]
            freshness_at = max(freshness_candidates) if freshness_candidates else None
            if total_memory_mb <= 0:
                continue
            if freshness_at is None or (now - freshness_at).total_seconds() > stale_seconds:
                continue
            has_valid_gpu = True
            if is_normal:
                return True
            if not is_overloaded:
                return True
        return has_valid_gpu

    def _worker_can_run_task(self, worker_row_id: int, task: Task) -> bool:
        if not task.webapp_id:
            return True
        return self._worker_has_dispatchable_gpu(worker_row_id)

    def _worker_heat_state(self, worker_row_id: int, webapp_id: str) -> tuple[float, datetime | None]:
        row = self.db.execute(
            select(WorkerWebappHeat.heat_score, WorkerWebappHeat.last_run_at).where(
                WorkerWebappHeat.worker_id == worker_row_id,
                WorkerWebappHeat.webapp_id == webapp_id,
            )
        ).fetchone()
        if row is None:
            return 0.0, None
        return float(row[0] or 0.0), ensure_utc8(row[1]) if row[1] is not None else None

    def _is_preferred_heat_worker(self, worker_row_id: int, task: Task) -> bool:
        webapp_id = task.webapp_id
        if not webapp_id:
            return True
        self_heat, self_last_run_at = self._worker_heat_state(worker_row_id, webapp_id)
        other_rows = list(
            self.db.execute(
                select(Worker.id)
                .select_from(Worker)
                .where(
                    Worker.id != worker_row_id,
                    Worker.status == "online",
                    Worker.current_task_count < Worker.max_concurrency,
                )
            )
        )
        sentinel_last_run_at = now_utc().replace(year=1970, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        for row in other_rows:
            other_id = int(row[0])
            if not self._worker_can_run_task(worker_row_id=other_id, task=task):
                continue
            other_heat, other_last_run_at = self._worker_heat_state(other_id, webapp_id)
            if (
                self_heat <= 0
                and self_last_run_at is None
                and other_heat <= 0
                and other_last_run_at is None
            ):
                continue
            if other_heat > self_heat:
                return False
            if (
                other_heat == self_heat
                and (other_last_run_at or sentinel_last_run_at) > (self_last_run_at or sentinel_last_run_at)
            ):
                return False
            if (
                other_heat == self_heat
                and (other_last_run_at or sentinel_last_run_at) == (self_last_run_at or sentinel_last_run_at)
                and other_id < worker_row_id
            ):
                return False
        return True

    def _log_scheduling(self, level: str, event: str, **extra) -> None:
        if not self.settings.scheduling.SCHEDULING_LOG_ENABLED:
            return
        payload = {"event": event}
        payload.update(extra)
        decision_reason = str(extra.get("decision_reason") or event)
        self.db.add(
            SchedulingLog(
                task_id=extra.get("task_id"),
                worker_id=extra.get("worker_row_id"),
                webapp_id=extra.get("webapp_id"),
                level=level,
                event=event,
                decision_reason=decision_reason[:255],
                detail=payload,
            )
        )
        getattr(logger, level)(event, extra=payload)

    def _record_webapp_heat(self, worker_row_id: int, webapp_id: str) -> None:
        worker = self.db.get(Worker, worker_row_id)
        if worker is None:
            return
        row = self.db.scalar(
            select(WorkerWebappHeat).where(
                WorkerWebappHeat.worker_id == worker_row_id,
                WorkerWebappHeat.webapp_id == webapp_id,
            )
        )
        if row is None:
            row = WorkerWebappHeat(
                worker_id=worker_row_id,
                webapp_id=webapp_id,
                heat_score=0.0,
                consecutive_count=0,
            )
        if worker.last_webapp_id == webapp_id:
            row.consecutive_count = int(row.consecutive_count or 0) + 1
        else:
            row.consecutive_count = 1
            worker.last_webapp_id = webapp_id
            self.db.add(worker)
        alpha = float(self.settings.scheduling.WEBAPP_HEAT_ALPHA)
        base = 1.0
        row.heat_score = float(row.heat_score or 0.0) + base + alpha * max(0, int(row.consecutive_count) - 1)
        row.last_run_at = now_utc()
        self.db.add(row)
