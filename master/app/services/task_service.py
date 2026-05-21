import base64
import io
import logging
import zipfile
from datetime import timedelta
from pathlib import PurePath

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from master.app.core.errors import AppError, ValidationAppError
from master.app.models.entities import SchedulingLog, WebappWorkflow, Worker, WorkerGPU
from master.app.repositories.task_repo import TaskRepository
from master.app.repositories.webapp_repo import WebappRepository
from master.app.services.webapp_mapping_rebuilder import WorkflowOverrideApplier
from shared.config import get_settings
from shared.storage.factory import build_storage_gateway
from shared.timezone import ensure_utc8, isoformat_utc8, now_utc

logger = logging.getLogger("master.task_service")


def trigger_dispatch_push_after_task() -> None:
    try:
        from master.app.db.session import SessionLocal
        from master.app.repositories.worker_repo import WorkerRepository
        from master.app.services.worker_service import WorkerService

        with SessionLocal() as db:
            service = WorkerService(db)
            service.trigger_dispatch_push()
    except Exception as e:
        logger.warning(f"Failed to trigger dispatch push: {e}")


class TaskService:
    _WEBAPP_RUN_MODE_TO_VRAM_MB = {
        "8g": 8 * 1024,
        "16g": 16 * 1024,
        "24g": 24 * 1024,
        "32g": 32 * 1024,
        "48g": 48 * 1024,
    }

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repo = TaskRepository(db)
        self.webapp_repo = WebappRepository(db)
        self.override_applier = WorkflowOverrideApplier()
        self.settings = get_settings()

    @classmethod
    def _resolve_webapp_required_vram_mb(cls, run_mode: str | None) -> int | None:
        return cls._WEBAPP_RUN_MODE_TO_VRAM_MB.get(str(run_mode or "").strip().lower())

    @staticmethod
    def _format_vram_gb(required_vram_mb: int | None) -> str:
        if required_vram_mb is None:
            return "-"
        return f"{required_vram_mb / 1024:.0f}GB"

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
        self.db.flush()
        getattr(logger, level)(event, extra=payload)

    def _gpu_is_dispatchable(
        self,
        total_memory_mb: int,
        is_normal: bool,
        updated_at: object | None,
        normal_since: object | None,
        overload_since: object | None,
    ) -> bool:
        if total_memory_mb <= 0:
            return False
        if not is_normal:
            return False
        updated_at_utc8 = ensure_utc8(updated_at) if updated_at is not None else None
        normal_since_utc8 = ensure_utc8(normal_since) if normal_since is not None else None
        overload_since_utc8 = ensure_utc8(overload_since) if overload_since is not None else None
        freshness_candidates = [
            item for item in (updated_at_utc8, normal_since_utc8, overload_since_utc8) if item is not None
        ]
        freshness_at = max(freshness_candidates) if freshness_candidates else None
        if freshness_at is None:
            return False
        stale_seconds = int(self.settings.scheduling.GPU_STATE_STALE_SEC)
        if (now_utc() - freshness_at).total_seconds() > stale_seconds:
            return False
        return True

    def _list_online_worker_gpu_states(self) -> list[dict]:
        rows = self.db.execute(
            select(
                Worker.id,
                Worker.worker_id,
                WorkerGPU.total_memory_mb,
                WorkerGPU.is_normal,
                WorkerGPU.updated_at,
                WorkerGPU.normal_since,
                WorkerGPU.overload_since,
                WorkerGPU.process_count,
            )
            .select_from(Worker)
            .join(WorkerGPU, WorkerGPU.worker_id == Worker.id, isouter=True)
            .where(Worker.status == "online", Worker.current_task_count < Worker.max_concurrency)
            .order_by(Worker.id, WorkerGPU.gpu_index)
        ).all()
        workers: dict[int, dict] = {}
        for row in rows:
            worker_row_id = int(row.id)
            state = workers.setdefault(
                worker_row_id,
                {
                    "worker_row_id": worker_row_id,
                    "worker_id": str(row.worker_id),
                    "max_total_memory_mb": 0,
                    "total_process_count": 0,
                    "eligible_gpu_count": 0,
                },
            )
            total_memory_mb = int(row.total_memory_mb or 0)
            state["max_total_memory_mb"] = max(state["max_total_memory_mb"], total_memory_mb)
            if total_memory_mb > 0:
                if self._gpu_is_dispatchable(
                    total_memory_mb=total_memory_mb,
                    is_normal=bool(row.is_normal),
                    updated_at=row.updated_at,
                    normal_since=row.normal_since,
                    overload_since=row.overload_since,
                ):
                    state["eligible_gpu_count"] += 1
            state["total_process_count"] += int(row.process_count or 0)
        return list(workers.values())

    def _ensure_webapp_task_has_eligible_worker(self, webapp_id: str, required_vram_mb: int | None) -> None:
        worker_states = self._list_online_worker_gpu_states()
        if not worker_states:
            self._log_scheduling(
                "info",
                "webapp_submit_queued_no_online_worker",
                webapp_id=webapp_id,
                required_vram_gb=self._format_vram_gb(required_vram_mb),
                decision_reason="当前没有在线且可接单的 worker，任务已入队等待可用节点",
            )
            return
        candidates = [
            item
            for item in worker_states
            if int(item["eligible_gpu_count"]) > 0
        ]
        online_worker_ids = [
            str(item.get("worker_id") or "").strip()
            for item in worker_states
            if str(item.get("worker_id") or "").strip()
        ]
        if candidates:
            self._log_scheduling(
                "info",
                "webapp_submit_eligible_worker_found",
                webapp_id=webapp_id,
                worker_row_id=candidates[0].get("worker_row_id"),
                required_vram_gb=self._format_vram_gb(required_vram_mb),
                candidate_count=len(candidates),
                candidate_worker_ids=[
                    str(item.get("worker_id") or "").strip()
                    for item in candidates
                    if str(item.get("worker_id") or "").strip()
                ],
                decision_reason="检测到 GPU 在线且状态正常的 worker",
            )
            return
        self._log_scheduling(
            "info",
            "webapp_submit_queued_waiting_gpu_normal",
            webapp_id=webapp_id,
            worker_row_id=worker_states[0].get("worker_row_id"),
            required_vram_gb=self._format_vram_gb(required_vram_mb),
            online_worker_count=len(worker_states),
            online_worker_ids=online_worker_ids,
            candidate_count=len(candidates),
            decision_reason="当前无 GPU 在线且状态正常的 worker，任务已入队等待调度",
        )

    def _validate_input_files(self, input_files: list[dict] | None) -> list[dict] | None:
        if not input_files:
            return input_files
        results: list[dict] = []
        for item in input_files:
            node_id = str(item.get("nodeId", "")).strip()
            field_name = item.get("fieldName")
            file_name = str(item.get("fileName", "")).strip()
            pure = PurePath(file_name)
            if not node_id or not file_name or pure.name != file_name or ".." in pure.parts:
                raise ValidationAppError("invalid input_files")
            results.append({"nodeId": node_id, "fieldName": field_name, "fileName": file_name})
        return results

    @staticmethod
    def _safe_filename(filename: str, error_message: str) -> str:
        candidate = str(filename or "").strip()
        pure = PurePath(candidate)
        if not candidate or pure.name != candidate or ".." in pure.parts:
            raise ValidationAppError(error_message)
        return candidate

    def _inline_webapp_file_content(self, node_info_list: list[dict]) -> tuple[list[dict], list[dict]]:
        if not node_info_list:
            return [], []
        gateway = build_storage_gateway(self.settings)
        prepared: list[dict] = []
        collected_files: list[dict] = []
        for item in node_info_list:
            if not isinstance(item, dict):
                continue
            payload = dict(item)
            field_type = str(payload.get("fieldType") or "").strip().upper()
            if field_type != "IMAGE" or payload.get("fileContent"):
                prepared.append(payload)
                continue
            field_value = payload.get("fieldValue")
            if field_value in {None, ""}:
                prepared.append(payload)
                continue
            safe_name = self._safe_filename(str(field_value), "invalid image field filename")
            try:
                with gateway.open_stream("resource", safe_name, kind="input") as rf:
                    file_bytes = rf.read()
            except FileNotFoundError:
                prepared.append(payload)
                continue
            payload["fileContent"] = base64.b64encode(file_bytes).decode("utf-8")
            original_filename = str(payload.get("originalFilename") or safe_name).strip()
            try:
                payload["originalFilename"] = self._safe_filename(original_filename, "invalid image original filename")
            except ValidationAppError:
                payload["originalFilename"] = safe_name
            prepared.append(payload)
            node_id = str(payload.get("nodeId", "")).strip()
            field_name = payload.get("fieldName")
            collected_files.append({"nodeId": node_id, "fieldName": field_name, "fileName": safe_name})
        return prepared, collected_files

    def submit_task(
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
    ) -> tuple[int, bool]:
        if not isinstance(workflow_json, dict) or not workflow_json:
            raise ValidationAppError("workflow_json must be non-empty object")
        normalized = self._validate_input_files(input_files)
        try:
            task, replay = self.repo.create_task(
                workflow_json=workflow_json,
                webapp_id=webapp_id,
                webapp_node_info=webapp_node_info,
                input_files=normalized,
                priority=priority,
                client_request_id=client_request_id,
                submitted_by_user_id=submitted_by_user_id,
                submitted_by_username=submitted_by_username,
                submitted_by_permissions=submitted_by_permissions,
                required_vram_mb=required_vram_mb,
            )
        except IntegrityError as exc:
            raise AppError(code="VALIDATION_ERROR", message=str(exc), status_code=400) from exc
        trigger_dispatch_push_after_task()
        return int(task.id), replay

    def submit_webapp_task(
        self,
        webapp_id: str,
        node_info_list: list[dict],
        priority: int,
        client_request_id: str | None,
        requester_user_id: str | None,
        requester_username: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> tuple[int, bool, dict | None]:
        workflow_row = self.webapp_repo.get_accessible_workflow(
            webapp_id=webapp_id,
            owner_user_id=requester_user_id,
            allow_published=True,
        )
        if workflow_row is None:
            raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
        workflow = workflow_row.workflow_json
        updated, node_errors = self.override_applier.apply_with_node_errors(workflow, node_info_list)
        if node_errors and self.settings.api.MAPPING_STRICT_MODE:
            raise ValidationAppError("node mapping failed", node_errors=node_errors)
        prepared_node_info, collected_input_files = self._inline_webapp_file_content(node_info_list)
        required_vram_mb = self._resolve_webapp_required_vram_mb(workflow_row.run_mode)
        self._ensure_webapp_task_has_eligible_worker(webapp_id=webapp_id, required_vram_mb=required_vram_mb)
        task_id, replay = self.submit_task(
            workflow_json=updated,
            webapp_id=webapp_id,
            webapp_node_info=prepared_node_info,
            input_files=collected_input_files or None,
            priority=priority,
            client_request_id=client_request_id,
            submitted_by_user_id=requester_user_id,
            submitted_by_username=requester_username,
            submitted_by_permissions=requester_permissions,
            required_vram_mb=required_vram_mb,
        )
        return task_id, replay, (node_errors or None)

    def _resolve_worker_ids(self, rows: list) -> dict[int, str]:
        worker_row_ids = sorted({int(item.assigned_worker_id) for item in rows if item.assigned_worker_id is not None})
        if not worker_row_ids:
            return {}
        worker_rows = self.db.execute(select(Worker.id, Worker.worker_id).where(Worker.id.in_(worker_row_ids))).all()
        return {int(row.id): str(row.worker_id) for row in worker_rows}

    def _resolve_webapp_names(self, webapp_ids: list[str | None]) -> dict[str, str]:
        normalized_ids = sorted({str(item).strip() for item in webapp_ids if str(item or "").strip()})
        if not normalized_ids:
            return {}
        rows = self.db.execute(
            select(WebappWorkflow.webapp_id, WebappWorkflow.name).where(WebappWorkflow.webapp_id.in_(normalized_ids))
        ).all()
        return {str(row.webapp_id): str(row.name or row.webapp_id) for row in rows}

    def _assert_task_access(
        self,
        task,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
        global_permission_codes: tuple[str, ...] = (),
    ) -> None:
        if requester_user_id is None:
            return
        if str(task.submitted_by_user_id or "") == str(requester_user_id):
            return
        permission_set = {str(item or "").strip() for item in (requester_permissions or [])}
        if any(code in permission_set for code in global_permission_codes):
            return
        raise AppError(code="TASK_NOT_FOUND", message=f"task {task.id} not found", status_code=404)

    def get_task(
        self,
        task_id: int,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> dict:
        task = self.repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        self._assert_task_access(
            task,
            requester_user_id=requester_user_id,
            requester_permissions=requester_permissions,
            global_permission_codes=("task:read_global",),
        )
        webapp_name_map = self._resolve_webapp_names([task.webapp_id])
        worker_id = None
        if task.assigned_worker_id is not None:
            worker = self.db.execute(
                select(Worker.worker_id).where(Worker.id == int(task.assigned_worker_id))
            ).scalar_one_or_none()
            worker_id = str(worker) if worker else None
        return {
            "task_id": str(task.id),
            "webapp_id": task.webapp_id,
            "webapp_name": webapp_name_map.get(str(task.webapp_id), task.webapp_id) if task.webapp_id else None,
            "status": task.status,
            "progress": task.progress,
            "outputs": task.outputs or [],
            "failedReason": task.error_message,
            "error_code": task.error_code,
            "error_message": task.error_message,
            "node_errors": task.node_errors,
            "nodeInfoList": task.webapp_node_info or [],
            "worker_id": worker_id,
        }

    def list_tasks(
        self,
        page: int,
        page_size: int,
        status: str | None,
        since_days: int | None = None,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> dict:
        permission_set = {str(item or "").strip() for item in (requester_permissions or [])}
        submitted_by_user_id = None if "task:read_global" in permission_set else requester_user_id
        rows, total = self.repo.list_tasks(
            page=page,
            page_size=page_size,
            status=status,
            since_days=since_days,
            submitted_by_user_id=submitted_by_user_id,
        )
        worker_id_map = self._resolve_worker_ids(rows)
        webapp_name_map = self._resolve_webapp_names([item.webapp_id for item in rows])
        retention_days = since_days if since_days is not None else None
        oldest_created_at = (
            isoformat_utc8(now_utc() - timedelta(days=int(since_days))) if since_days is not None else None
        )
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "retention_days": retention_days,
            "oldest_created_at": oldest_created_at,
            "items": [
                {
                    "task_id": str(item.id),
                    "webapp_id": item.webapp_id,
                    "webapp_name": webapp_name_map.get(str(item.webapp_id), item.webapp_id) if item.webapp_id else None,
                    "status": item.status,
                    "submitted_by_user_id": item.submitted_by_user_id,
                    "submitted_by_username": item.submitted_by_username,
                    "progress": item.progress,
                    "worker_id": worker_id_map.get(int(item.assigned_worker_id)) if item.assigned_worker_id else None,
                    "assigned_worker_id": worker_id_map.get(int(item.assigned_worker_id))
                    if item.assigned_worker_id
                    else None,
                    "created_at": isoformat_utc8(item.created_at),
                    "assigned_at": isoformat_utc8(item.assigned_at) if item.assigned_at else None,
                    "started_at": isoformat_utc8(item.started_at) if item.started_at else None,
                    "completed_at": isoformat_utc8(item.completed_at) if item.completed_at else None,
                    "priority": item.priority,
                    "retry_count": item.retry_count,
                    "max_retries": item.max_retries,
                    "schedule_attempt": item.schedule_attempt,
                    "error_code": item.error_code,
                    "error_message": item.error_message,
                    "failedReason": item.error_message,
                    "node_errors": item.node_errors,
                }
                for item in rows
            ],
        }

    def cancel_task(
        self,
        task_id: int,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> dict:
        task = self.repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        self._assert_task_access(
            task,
            requester_user_id=requester_user_id,
            requester_permissions=requester_permissions,
            global_permission_codes=("task:update_global",),
        )
        task = self.repo.cancel_task(task)
        return {"task_id": str(task.id), "status": task.status}

    def delete_task(
        self,
        task_id: int,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> dict:
        task = self.repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        self._assert_task_access(
            task,
            requester_user_id=requester_user_id,
            requester_permissions=requester_permissions,
            global_permission_codes=("task:delete_global",),
        )
        if task.status not in {"completed", "failed", "cancelled"}:
            raise AppError(
                code="TASK_DELETE_NOT_ALLOWED",
                message="only completed, failed or cancelled tasks can be deleted",
                status_code=400,
            )
        deleted_task_id = self.repo.delete_task(task)
        return {"task_id": str(deleted_task_id), "deleted": True}

    def get_output_stream(
        self,
        task_id: int,
        filename: str,
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ):
        task = self.repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        self._assert_task_access(
            task,
            requester_user_id=requester_user_id,
            requester_permissions=requester_permissions,
            global_permission_codes=("task:read_global",),
        )
        gateway = build_storage_gateway(self.settings)
        return gateway.open_stream(str(task_id), filename, kind="output")

    def batch_delete_tasks(
        self,
        task_ids: list[int],
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ) -> dict:
        deleted_ids: list[int] = []
        failed_ids: list[dict] = []
        allowed_statuses = {"completed", "failed", "cancelled"}
        for task_id in task_ids:
            task = self.repo.get_by_id(task_id)
            if task is None:
                failed_ids.append({"task_id": task_id, "reason": "not_found"})
                continue
            try:
                self._assert_task_access(
                    task,
                    requester_user_id=requester_user_id,
                    requester_permissions=requester_permissions,
                    global_permission_codes=("task:delete_global",),
                )
                if task.status not in allowed_statuses:
                    failed_ids.append({"task_id": task_id, "reason": "status_not_allowed", "status": task.status})
                    continue
                self.repo.delete_task(task)
                deleted_ids.append(task_id)
            except AppError as e:
                failed_ids.append({"task_id": task_id, "reason": e.code})
        return {"deleted": deleted_ids, "failed": failed_ids, "total": len(task_ids)}

    def batch_download_outputs(
        self,
        task_ids: list[int],
        requester_user_id: str | None = None,
        requester_permissions: list[str] | None = None,
    ):
        zip_buffer = io.BytesIO()
        gateway = build_storage_gateway(self.settings)
        files_added = 0
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            for task_id in task_ids:
                task = self.repo.get_by_id(task_id)
                if task is None:
                    continue
                try:
                    self._assert_task_access(
                        task,
                        requester_user_id=requester_user_id,
                        requester_permissions=requester_permissions,
                        global_permission_codes=("task:read_global",),
                    )
                    outputs = task.outputs or []
                    for item in outputs:
                        filename = item.get("filename") if isinstance(item, dict) else None
                        if not filename:
                            continue
                        try:
                            stream = gateway.open_stream(str(task_id), filename, kind="output")
                            content = stream.read()
                            arcname = f"task_{task_id}/{filename}"
                            zf.writestr(arcname, content)
                            files_added += 1
                        except Exception:
                            pass
                except AppError:
                    continue
        if files_added == 0:
            raise AppError(code="NO_OUTPUTS", message="no output files found for selected tasks", status_code=404)
        zip_buffer.seek(0)
        return zip_buffer
