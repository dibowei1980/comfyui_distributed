import logging
import queue
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from master.app.core.auth import hash_worker_token
from master.app.core.errors import AppError
from master.app.core.ws_manager import push_dispatch_to_worker_sync, ws_manager
from master.app.db.session import SessionLocal
from master.app.repositories.task_repo import TaskRepository
from master.app.repositories.worker_repo import WorkerRepository
from master.app.utils.input_storage_signature import read_input_storage_lock
from master.app.utils.model_storage_signature import read_model_storage_lock
from shared.config import get_settings
from shared.storage.factory import build_storage_gateway
from shared.timezone import ensure_utc8, now_utc, parse_datetime_utc8


@dataclass
class _GpuSyncMessage:
    worker_id: str
    status: str
    pinned_bytes: int
    pinned_ratio: float | None
    cache_full: bool
    gpus: list[dict]
    model_cache_items: list[dict]
    gpu_state_version: int
    gpu_state_timestamp: datetime
    gpu_state_signature: str | None
    source: str
    enqueued_at: datetime


class _GpuSyncProcessor:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.logger = logging.getLogger("master.gpu_sync")
        self._queue: queue.Queue[_GpuSyncMessage] = queue.Queue(
            maxsize=int(self.settings.api.GPU_SYNC_EVENT_QUEUE_SIZE)
        )
        self._index_lock = threading.Lock()
        self._metrics_lock = threading.Lock()
        self._started = False
        self._workers: list[threading.Thread] = []
        self._state_index: dict[str, dict[str, Any]] = {}
        self._metrics: dict[str, float | int] = {
            "received_total": 0,
            "accepted_total": 0,
            "dropped_stale_total": 0,
            "dropped_queue_full_total": 0,
            "applied_total": 0,
            "apply_failed_total": 0,
            "confirm_success_total": 0,
            "confirm_failed_total": 0,
            "inconsistency_total": 0,
            "latency_ms_total": 0.0,
            "last_latency_ms": 0.0,
        }

    def _normalize_timestamp(self, value: str | datetime | None) -> datetime:
        parsed = parse_datetime_utc8(value)
        if parsed is None:
            return now_utc()
        ensured = ensure_utc8(parsed)
        return ensured if ensured is not None else now_utc()

    def _is_stale_locked(self, worker_id: str, version: int, timestamp: datetime) -> bool:
        prev = self._state_index.get(worker_id)
        if prev is None:
            return False
        prev_version = int(prev.get("gpu_state_version", 0) or 0)
        prev_ts = parse_datetime_utc8(prev.get("gpu_state_timestamp")) or now_utc()
        if version < prev_version:
            if timestamp > prev_ts:
                return False
            return True
        if version == prev_version and timestamp <= prev_ts:
            return True
        tolerance_sec = int(self.settings.api.GPU_SYNC_STALE_TOLERANCE_SEC)
        if timestamp < prev_ts and (prev_ts - timestamp).total_seconds() >= tolerance_sec:
            return True
        return False

    def _update_state_locked(
        self,
        *,
        worker_id: str,
        version: int,
        timestamp: datetime,
        signature: str | None,
        gpus: list[dict] | None,
        status: str | None,
        source: str,
    ) -> None:
        prev = self._state_index.get(worker_id)
        if prev is not None and int(prev.get("gpu_state_version", 0) or 0) == version:
            prev_sig = str(prev.get("gpu_state_signature") or "")
            next_sig = str(signature or "")
            if prev_sig and next_sig and prev_sig != next_sig:
                with self._metrics_lock:
                    self._metrics["inconsistency_total"] = int(self._metrics["inconsistency_total"]) + 1
        self._state_index[worker_id] = {
            "gpu_state_version": int(version),
            "gpu_state_timestamp": timestamp,
            "gpu_state_signature": signature,
            "gpus": list(gpus or []),
            "status": str(status or "online"),
            "source": source,
            "updated_at": now_utc(),
        }

    def _record_metric(self, key: str, delta: int = 1) -> None:
        with self._metrics_lock:
            self._metrics[key] = int(self._metrics.get(key, 0) or 0) + delta

    def observe_sync_state(
        self,
        *,
        worker_id: str,
        gpu_state_version: int,
        gpu_state_timestamp: str | datetime | None,
        gpu_state_signature: str | None,
        gpus: list[dict] | None,
        status: str,
        source: str,
    ) -> bool:
        ts = self._normalize_timestamp(gpu_state_timestamp)
        version = max(0, int(gpu_state_version or 0))
        self._record_metric("received_total")
        with self._index_lock:
            if self._is_stale_locked(worker_id, version, ts):
                self._record_metric("dropped_stale_total")
                return False
            self._update_state_locked(
                worker_id=worker_id,
                version=version,
                timestamp=ts,
                signature=gpu_state_signature,
                gpus=gpus,
                status=status,
                source=source,
            )
        self._record_metric("accepted_total")
        return True

    def enqueue_state(
        self,
        *,
        worker_id: str,
        status: str,
        pinned_bytes: int,
        pinned_ratio: float | None,
        cache_full: bool,
        gpus: list[dict],
        model_cache_items: list[dict],
        gpu_state_version: int,
        gpu_state_timestamp: str | datetime | None,
        gpu_state_signature: str | None,
        source: str,
    ) -> bool:
        accepted = self.observe_sync_state(
            worker_id=worker_id,
            gpu_state_version=gpu_state_version,
            gpu_state_timestamp=gpu_state_timestamp,
            gpu_state_signature=gpu_state_signature,
            gpus=gpus,
            status=status,
            source=source,
        )
        if not accepted:
            return False
        self._ensure_started()
        message = _GpuSyncMessage(
            worker_id=worker_id,
            status=status,
            pinned_bytes=int(pinned_bytes or 0),
            pinned_ratio=pinned_ratio,
            cache_full=bool(cache_full),
            gpus=list(gpus or []),
            model_cache_items=list(model_cache_items or []),
            gpu_state_version=max(0, int(gpu_state_version or 0)),
            gpu_state_timestamp=self._normalize_timestamp(gpu_state_timestamp),
            gpu_state_signature=gpu_state_signature,
            source=source,
            enqueued_at=now_utc(),
        )
        try:
            self._queue.put_nowait(message)
            return True
        except queue.Full:
            self._record_metric("dropped_queue_full_total")
            return False

    def _ensure_started(self) -> None:
        if self._started:
            return
        with self._index_lock:
            if self._started:
                return
            worker_threads = max(1, int(self.settings.api.GPU_SYNC_WORKER_THREADS))
            for idx in range(worker_threads):
                thread = threading.Thread(target=self._loop, kwargs={"worker_index": idx}, daemon=True)
                thread.start()
                self._workers.append(thread)
            self._started = True

    def _loop(self, *, worker_index: int) -> None:
        while True:
            message = self._queue.get()
            try:
                with SessionLocal() as db:
                    repo = WorkerRepository(db)
                    worker_row = repo.heartbeat(
                        message.worker_id,
                        status=message.status,
                        gpus=message.gpus,
                        model_cache_items=message.model_cache_items,
                        touch_heartbeat=False,
                    )
                    if worker_row is None:
                        self._record_metric("apply_failed_total")
                    else:
                        gpu_state_ts = ensure_utc8(message.gpu_state_timestamp) or now_utc()
                        latency_ms = max(
                            0.0,
                            (now_utc() - gpu_state_ts).total_seconds() * 1000,
                        )
                        with self._metrics_lock:
                            self._metrics["applied_total"] = int(self._metrics["applied_total"]) + 1
                            self._metrics["latency_ms_total"] = float(self._metrics["latency_ms_total"]) + latency_ms
                            self._metrics["last_latency_ms"] = latency_ms
            except Exception:
                self._record_metric("apply_failed_total")
                self.logger.exception(
                    "gpu_sync_apply_failed",
                    extra={
                        "event": "gpu_sync_apply_failed",
                        "worker_id": message.worker_id,
                        "gpu_state_version": message.gpu_state_version,
                        "source": message.source,
                        "worker_thread": worker_index,
                    },
                )
            finally:
                self._queue.task_done()

    def _is_gpu_realtime_eligible(self, gpu: dict, _required_vram_mb: int | None) -> bool:
        total_memory_mb = int(gpu.get("total_memory_mb", 0) or 0)
        is_normal = bool(gpu.get("is_normal", False))
        if total_memory_mb <= 0:
            return False
        if not is_normal:
            return False
        return True

    def confirm_worker_gpu(self, worker_id: str, required_vram_mb: int | None) -> tuple[bool, str]:
        with self._index_lock:
            state = dict(self._state_index.get(worker_id) or {})
        if not state:
            self._record_metric("confirm_success_total")
            return True, "missing_realtime_state_allow"
        state_ts = parse_datetime_utc8(state.get("gpu_state_timestamp"))
        if state_ts is None:
            self._record_metric("confirm_success_total")
            return True, "missing_timestamp_allow"
        max_age_sec = int(self.settings.api.GPU_SYNC_CONFIRM_MAX_AGE_SEC)
        age_sec = max(0.0, (now_utc() - state_ts).total_seconds())
        if age_sec > max_age_sec:
            self._record_metric("confirm_failed_total")
            return False, "gpu_state_stale"
        gpus = state.get("gpus") if isinstance(state.get("gpus"), list) else []
        if not gpus:
            self._record_metric("confirm_failed_total")
            return False, "gpu_state_empty"
        if any(self._is_gpu_realtime_eligible(item, required_vram_mb) for item in gpus if isinstance(item, dict)):
            self._record_metric("confirm_success_total")
            return True, "ok"
        self._record_metric("confirm_failed_total")
        return False, "gpu_state_not_eligible"

    def metrics(self) -> dict[str, Any]:
        with self._metrics_lock:
            metrics = dict(self._metrics)
        applied_total = int(metrics.get("applied_total", 0) or 0)
        accepted_total = int(metrics.get("accepted_total", 0) or 0)
        receive_total = int(metrics.get("received_total", 0) or 0)
        metrics["queue_depth"] = int(self._queue.qsize())
        metrics["apply_success_rate"] = (applied_total / accepted_total) if accepted_total > 0 else 0.0
        metrics["push_success_rate"] = (accepted_total / receive_total) if receive_total > 0 else 0.0
        metrics["avg_latency_ms"] = (
            float(metrics.get("latency_ms_total", 0.0)) / applied_total if applied_total > 0 else 0.0
        )
        return metrics


_gpu_sync_processor = _GpuSyncProcessor()


def get_gpu_sync_metrics() -> dict[str, Any]:
    return _gpu_sync_processor.metrics()


@dataclass
class _DispatchEventRecord:
    task_id: int
    worker_id: str
    dispatched_at: datetime
    queue_wait_seconds: float
    attempts: int = 0
    acked: bool = False


class _DispatchTracker:
    def __init__(self) -> None:
        self.settings = get_settings()
        self._lock = threading.Lock()
        self._events: dict[int, _DispatchEventRecord] = {}
        self._metrics: dict[str, float | int] = {
            "dispatch_total": 0,
            "dispatch_error_total": 0,
            "queue_wait_duration_seconds_sum": 0.0,
            "queue_wait_duration_seconds_count": 0,
        }

    def on_dispatched(
        self,
        *,
        task_id: int,
        worker_id: str,
        created_at: datetime | None,
        dispatched_at: datetime | None = None,
    ) -> None:
        now = ensure_utc8(dispatched_at) if dispatched_at is not None else now_utc()
        now = now or now_utc()
        created = ensure_utc8(created_at) if created_at is not None else now
        created = created or now
        wait_seconds = max(0.0, (now - created).total_seconds())
        with self._lock:
            existing = self._events.get(task_id)
            attempts = int(existing.attempts) if existing is not None else 0
            self._events[task_id] = _DispatchEventRecord(
                task_id=task_id,
                worker_id=worker_id,
                dispatched_at=now,
                queue_wait_seconds=wait_seconds,
                attempts=attempts,
                acked=False,
            )
            self._metrics["dispatch_total"] = int(self._metrics["dispatch_total"]) + 1
            self._metrics["queue_wait_duration_seconds_sum"] = (
                float(self._metrics["queue_wait_duration_seconds_sum"]) + wait_seconds
            )
            self._metrics["queue_wait_duration_seconds_count"] = int(
                self._metrics["queue_wait_duration_seconds_count"]
            ) + 1

    def mark_ack(self, *, task_id: int, worker_id: str, accepted: bool) -> tuple[bool, int]:
        with self._lock:
            record = self._events.get(task_id)
            if record is None:
                return False, 0
            if record.worker_id != worker_id:
                return False, record.attempts
            if accepted:
                if record.acked:
                    return False, record.attempts
                record.acked = True
                return True, record.attempts
            record.attempts = int(record.attempts) + 1
            self._metrics["dispatch_error_total"] = int(self._metrics["dispatch_error_total"]) + 1
            return True, record.attempts

    def clear(self, *, task_id: int) -> None:
        with self._lock:
            self._events.pop(task_id, None)

    def remove_if_timed_out(self, *, timeout_sec: int, limit: int) -> list[_DispatchEventRecord]:
        expired: list[_DispatchEventRecord] = []
        now = now_utc()
        with self._lock:
            for task_id, record in list(self._events.items()):
                if len(expired) >= limit:
                    break
                if record.acked:
                    continue
                if (now - record.dispatched_at).total_seconds() >= timeout_sec:
                    expired.append(record)
            for record in expired:
                self._events.pop(int(record.task_id), None)
                self._metrics["dispatch_error_total"] = int(self._metrics["dispatch_error_total"]) + 1
        return expired

    def metrics(self) -> dict[str, float | int]:
        with self._lock:
            payload = dict(self._metrics)
        count = int(payload.get("queue_wait_duration_seconds_count", 0) or 0)
        queue_sum = float(payload.get("queue_wait_duration_seconds_sum", 0.0) or 0.0)
        payload["queue_wait_duration_seconds"] = (queue_sum / count) if count > 0 else 0.0
        payload["inflight_dispatch"] = len(self._events)
        return payload


_dispatch_tracker = _DispatchTracker()


def get_dispatch_metrics() -> dict[str, float | int]:
    return _dispatch_tracker.metrics()


class _SchedulerHealthTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._metrics: dict[str, float | int | str | list[str] | list[int]] = {
            "queue_wait_p99_seconds": 0.0,
            "idle_worker_unassigned_duration_seconds": 0.0,
            "available_worker_count": 0,
            "pending_count": 0,
            "available_worker_ids": [],
            "pending_task_ids": [],
            "last_snapshot_at": "",
        }

    def update(self, snapshot: dict, idle_worker_unassigned_duration_seconds: float) -> None:
        snapshot_at = ensure_utc8(snapshot.get("snapshot_at"))
        with self._lock:
            self._metrics["queue_wait_p99_seconds"] = float(snapshot.get("queue_wait_p99_seconds") or 0.0)
            self._metrics["idle_worker_unassigned_duration_seconds"] = float(
                max(0.0, idle_worker_unassigned_duration_seconds)
            )
            self._metrics["available_worker_count"] = int(snapshot.get("available_worker_count") or 0)
            self._metrics["pending_count"] = int(snapshot.get("pending_count") or 0)
            self._metrics["available_worker_ids"] = [
                str(item).strip()
                for item in list(snapshot.get("available_worker_ids") or [])
                if str(item).strip()
            ]
            self._metrics["pending_task_ids"] = [
                int(item)
                for item in list(snapshot.get("pending_task_ids") or [])
                if isinstance(item, (int, float, str))
            ]
            self._metrics["last_snapshot_at"] = snapshot_at.isoformat() if snapshot_at is not None else ""

    def metrics(self) -> dict[str, float | int | str | list[str] | list[int]]:
        with self._lock:
            return dict(self._metrics)


_scheduler_health_tracker = _SchedulerHealthTracker()


def update_scheduler_health_metrics(snapshot: dict, idle_worker_unassigned_duration_seconds: float) -> None:
    _scheduler_health_tracker.update(
        snapshot=snapshot,
        idle_worker_unassigned_duration_seconds=idle_worker_unassigned_duration_seconds,
    )


def get_scheduler_health_metrics() -> dict[str, float | int | str | list[str] | list[int]]:
    payload = _scheduler_health_tracker.metrics()
    dispatch_metrics = get_dispatch_metrics()
    dispatch_total = int(dispatch_metrics.get("dispatch_total", 0) or 0)
    dispatch_error_total = int(dispatch_metrics.get("dispatch_error_total", 0) or 0)
    payload["dispatch_failure_rate"] = (dispatch_error_total / dispatch_total) if dispatch_total > 0 else 0.0
    return payload


class WorkerService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.worker_repo = WorkerRepository(db)
        self.task_repo = TaskRepository(db)
        self.settings = get_settings()
        self.logger = logging.getLogger("master")
        self._model_storage_signature: dict | None = None
        self._input_storage_signature: dict | None = None

    def _get_model_storage_signature(self) -> dict | None:
        if self._model_storage_signature is None:
            self._model_storage_signature = read_model_storage_lock()
        return self._model_storage_signature

    def _get_input_storage_signature(self) -> dict | None:
        if self._input_storage_signature is None:
            self._input_storage_signature = read_input_storage_lock()
        return self._input_storage_signature

    def _resolve_status(
        self,
        *,
        status: str | None,
        pinned_bytes: int,
        pinned_ratio: float | None,
        cache_full: bool,
    ) -> tuple[str, bool]:
        normalized = str(status or "").strip().lower()
        if normalized in {"online", "offline", "cache_blocked"}:
            return normalized, normalized == "cache_blocked"
        ratio_hit = pinned_ratio is not None and pinned_ratio >= self.settings.api.CACHE_PINNED_ALERT_RATIO
        bytes_threshold = self.settings.api.CACHE_PINNED_ALERT_BYTES
        bytes_hit = bytes_threshold > 0 and pinned_bytes >= bytes_threshold
        blocked = bool(cache_full or ratio_hit or bytes_hit)
        return ("cache_blocked" if blocked else "online"), blocked

    def _run_recovery_maintenance(self) -> None:
        if self.db.bind is None or self.db.bind.dialect.name != "sqlite":
            return
        self.task_repo.recover_offline_tasks(self.settings.api.REQUEUE_BATCH_SIZE)
        self.task_repo.recover_stuck_assigned_tasks(
            assigned_expire_sec=self.settings.api.ASSIGNED_EXPIRE_SEC,
            batch_size=self.settings.api.REQUEUE_BATCH_SIZE,
        )
        self.task_repo.recover_timeout_running_tasks(self.settings.api.REQUEUE_BATCH_SIZE)
        self.task_repo.recover_stuck_cancelling_tasks(self.settings.api.REQUEUE_BATCH_SIZE)

    def _run_dispatch_maintenance(self) -> None:
        timeout_sec = int(self.settings.api.DISPATCH_ACK_TIMEOUT_SEC)
        expired_records = _dispatch_tracker.remove_if_timed_out(
            timeout_sec=timeout_sec,
            limit=int(self.settings.api.REQUEUE_BATCH_SIZE),
        )
        for record in expired_records:
            if ws_manager.is_connected(record.worker_id):
                continue
            worker = self.worker_repo.get_by_worker_id(record.worker_id)
            task = self.task_repo.get_by_id(int(record.task_id))
            if worker is None or task is None:
                continue
            if int(task.assigned_worker_id or 0) != int(worker.id):
                continue
            assigned_at = ensure_utc8(getattr(task, "assigned_at", None))
            tracked_at = ensure_utc8(record.dispatched_at)
            if assigned_at is None or tracked_at is None:
                continue
            if abs((assigned_at - tracked_at).total_seconds()) > 1:
                continue
            self.task_repo.requeue_assigned_task(
                task_id=int(record.task_id),
                error_code="DISPATCH_ACK_TIMEOUT",
                reason=f"ack timeout >= {timeout_sec}s",
            )

    def _build_dispatch_task(self, task: object, worker: object) -> dict:
        task_id = int(getattr(task, "id"))
        workflow_json = getattr(task, "workflow_json")
        runtime = workflow_json.get("runtime") if isinstance(workflow_json, dict) else {}
        webapp_node_info = getattr(task, "webapp_node_info") or []
        input_delivery_mode = getattr(worker, "input_delivery_mode", None)
        if input_delivery_mode != "nodeinfo_base64":
            webapp_node_info = self._strip_file_content_from_node_info(webapp_node_info)
        return {
            "task_id": str(task_id),
            "webapp_id": getattr(task, "webapp_id"),
            "webapp_node_info": webapp_node_info,
            "workflow_json": workflow_json,
            "input_files": getattr(task, "input_files") or [],
            "priority": int(getattr(task, "priority") or 0),
            "image": str((runtime or {}).get("image") or ""),
            "resource_requirements": {
                "required_vram_mb": self.task_repo._normalized_required_vram_mb(task),
                "required_models": getattr(task, "required_models") or [],
            },
            "timeout_sec": int(self.settings.api.TASK_EXEC_TIMEOUT_SEC),
            "retry_policy": {
                "retry_count": int(getattr(task, "retry_count") or 0),
                "max_retries": int(getattr(task, "max_retries") or 0),
            },
            "callback_url": str((runtime or {}).get("callback_url") or ""),
            "dispatch_status": "dispatched",
            "remote_task_id": getattr(task, "remote_task_id", None),
            "model_storage_signature": self._get_model_storage_signature(),
            "input_storage_signature": self._get_input_storage_signature(),
        }

    @staticmethod
    def _strip_file_content_from_node_info(node_info_list: list[dict]) -> list[dict]:
        if not node_info_list:
            return node_info_list
        result: list[dict] = []
        for item in node_info_list:
            if not isinstance(item, dict):
                result.append(item)
                continue
            payload = dict(item)
            payload.pop("fileContent", None)
            result.append(payload)
        return result

    def _dispatch_batch_for_worker(self, worker_id: str, trigger: str) -> tuple[object, dict]:
        worker_state = ws_manager.get_state_object(worker_id)
        worker = None
        
        if worker_state is not None and worker_state.can_dispatch():
            capacity = worker_state.get_capacity()
        else:
            worker = self.worker_repo.get_by_worker_id(worker_id)
            if worker is None:
                raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
            if worker.status == "cache_blocked":
                return worker, {"code": "CACHE_FULL_PINNED", "task": None, "tasks": [], "trigger": trigger}
            if worker.status != "online":
                return worker, {"code": "WORKER_OFFLINE", "task": None, "tasks": [], "trigger": trigger}
            capacity = max(0, int(worker.max_concurrency or 0) - int(worker.current_task_count or 0))
        
        if capacity <= 0:
            if worker is None:
                worker = self.worker_repo.get_by_worker_id(worker_id)
            return worker, {"code": "MAX_CONCURRENCY_REACHED", "task": None, "tasks": [], "trigger": trigger}
        
        if worker is None:
            worker = self.worker_repo.get_by_worker_id(worker_id)
            if worker is None:
                raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
        
        tasks: list[dict] = []
        dispatch_batch = int(self.settings.api.DISPATCH_BATCH_SIZE)
        if trigger == "poll":
            dispatch_batch = 1
        max_batch = min(capacity, dispatch_batch)
        for _ in range(max_batch):
            task = self.task_repo.assign_next_pending_for_worker(worker.id)
            if task is None:
                break
            required_vram_mb = self.task_repo._normalized_required_vram_mb(task)
            if task.webapp_id:
                confirmed, confirm_reason = _gpu_sync_processor.confirm_worker_gpu(worker.worker_id, required_vram_mb)
                if not confirmed:
                    db_still_dispatchable = bool(
                        self.task_repo._worker_can_run_task(worker_row_id=int(worker.id), task=task)
                    )
                    bypassable_reconfirm_reasons = {
                        "gpu_state_not_eligible",
                        "gpu_state_stale",
                        "gpu_state_empty",
                    }
                    if confirm_reason in bypassable_reconfirm_reasons and db_still_dispatchable:
                        self.logger.info(
                            "dispatch_reconfirm_bypassed",
                            extra={
                                "event": "dispatch_reconfirm_bypassed",
                                "task_id": int(task.id),
                                "worker_id": worker.worker_id,
                                "reason": confirm_reason,
                            },
                        )
                    else:
                        self.task_repo.requeue_assigned_task(
                            task_id=int(task.id),
                            error_code="GPU_RECONFIRM_FAILED",
                            reason=confirm_reason,
                        )
                        continue
            if trigger != "poll":
                _dispatch_tracker.on_dispatched(
                    task_id=int(task.id),
                    worker_id=worker.worker_id,
                    created_at=ensure_utc8(getattr(task, "created_at", None)),
                    dispatched_at=ensure_utc8(getattr(task, "assigned_at", None)),
                )
            tasks.append(self._build_dispatch_task(task, worker))
        if tasks:
            return worker, {"code": "OK", "task": tasks[0], "tasks": tasks, "trigger": trigger}
        return worker, {"code": "NO_TASK", "task": None, "tasks": [], "trigger": trigger}

    def register(
        self,
        worker_id: str,
        hostname: str,
        ip: str,
        max_concurrency: int,
        gpus: list[dict],
        token: str,
        input_delivery_mode: str | None = None,
        model_delivery_mode: str | None = None,
    ) -> dict:
        hashed = hash_worker_token(token) if token else ""
        worker = self.worker_repo.register_worker(
            worker_id=worker_id,
            hostname=hostname,
            ip=ip,
            max_concurrency=max_concurrency,
            auth_token_hash=hashed,
            gpus=gpus,
            input_delivery_mode=input_delivery_mode,
            model_delivery_mode=model_delivery_mode,
        )
        ws_manager.init_state(
            worker_id=worker.worker_id,
            max_concurrency=max_concurrency,
            input_delivery_mode=input_delivery_mode or "nodeinfo_base64",
            model_delivery_mode=model_delivery_mode or "nodeinfo_base64",
        )
        return {
            "worker_id": worker.worker_id,
            "status": worker.status,
            "model_storage_signature": self._get_model_storage_signature(),
            "input_storage_signature": self._get_input_storage_signature(),
        }

    def heartbeat(
        self,
        worker_id: str,
        status: str | None = None,
        pinned_bytes: int = 0,
        pinned_ratio: float | None = None,
        cache_full: bool = False,
        gpus: list[dict] | None = None,
        model_cache_items: list[dict] | None = None,
        gpu_state_version: int = 0,
        gpu_state_timestamp: str | None = None,
        gpu_state_signature: str | None = None,
    ) -> dict:
        resolved_status, blocked = self._resolve_status(
            status=status,
            pinned_bytes=pinned_bytes,
            pinned_ratio=pinned_ratio,
            cache_full=cache_full,
        )
        worker = self.worker_repo.get_by_worker_id(worker_id)
        if worker is not None:
            running_tasks = self.task_repo.get_running_tasks_by_worker(int(worker.id))
            if running_tasks and resolved_status == "online":
                resolved_status = "busy"
        worker = self.worker_repo.heartbeat(
            worker_id,
            status=resolved_status,
            gpus=gpus,
            model_cache_items=model_cache_items,
        )
        if worker is None:
            raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
        self._run_recovery_maintenance()
        self._run_dispatch_maintenance()
        if blocked:
            self.logger.warning(
                "worker cache pressure",
                extra={
                    "event": "worker_cache_pressure",
                    "worker_id": worker_id,
                    "pinned_bytes": pinned_bytes,
                    "pinned_ratio": pinned_ratio,
                    "cache_full": cache_full,
                },
            )
        if gpus is not None:
            _gpu_sync_processor.observe_sync_state(
                worker_id=worker_id,
                gpu_state_version=gpu_state_version,
                gpu_state_timestamp=gpu_state_timestamp,
                gpu_state_signature=gpu_state_signature,
                gpus=gpus,
                status=resolved_status,
                source="heartbeat",
            )
        _, dispatch = self._dispatch_batch_for_worker(worker_id, trigger="heartbeat")
        cancel_tasks: list[dict] = []
        if worker is not None:
            cancelling = self.task_repo.get_cancelling_tasks_by_worker(int(worker.id))
            for task in cancelling:
                remote_task_id = getattr(task, "remote_task_id", None)
                cancel_tasks.append({
                    "task_id": int(task.id),
                    "remote_task_id": remote_task_id,
                })
        return {
            "worker_id": worker.worker_id,
            "status": worker.status,
            "cache_metrics": {
                "pinned_bytes": pinned_bytes,
                "pinned_ratio": pinned_ratio,
                "cache_full": cache_full,
                "threshold_triggered": blocked,
            },
            "dispatch": dispatch,
            "cancel_tasks": cancel_tasks,
            "input_storage_signature": self._get_input_storage_signature(),
            "model_storage_signature": self._get_model_storage_signature(),
        }

    def report_state(
        self,
        worker_id: str,
        status: str,
        pinned_bytes: int = 0,
        pinned_ratio: float | None = None,
        cache_full: bool = False,
        gpus: list[dict] | None = None,
        model_cache_items: list[dict] | None = None,
        gpu_state_version: int = 0,
        gpu_state_timestamp: str | None = None,
        gpu_state_signature: str | None = None,
    ) -> dict:
        resolved_status, blocked = self._resolve_status(
            status=status,
            pinned_bytes=pinned_bytes,
            pinned_ratio=pinned_ratio,
            cache_full=cache_full,
        )
        worker = self.worker_repo.heartbeat(
            worker_id,
            status=resolved_status,
            gpus=gpus if gpus is not None else [],
            model_cache_items=model_cache_items if model_cache_items is not None else [],
            touch_heartbeat=False,
        )
        if worker is None:
            raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
        if blocked:
            self.logger.warning(
                "worker cache pressure",
                extra={
                    "event": "worker_cache_pressure",
                    "worker_id": worker_id,
                    "pinned_bytes": pinned_bytes,
                    "pinned_ratio": pinned_ratio,
                    "cache_full": cache_full,
                },
            )
        _gpu_sync_processor.observe_sync_state(
            worker_id=worker_id,
            gpu_state_version=gpu_state_version,
            gpu_state_timestamp=gpu_state_timestamp,
            gpu_state_signature=gpu_state_signature,
            gpus=gpus if gpus is not None else [],
            status=resolved_status,
            source="state_report",
        )
        self._run_dispatch_maintenance()
        _, dispatch = self._dispatch_batch_for_worker(worker_id, trigger="state_report")
        return {
            "worker_id": worker.worker_id,
            "status": worker.status,
            "dispatch": dispatch,
        }

    def push_gpu_state(
        self,
        worker_id: str,
        status: str,
        pinned_bytes: int = 0,
        pinned_ratio: float | None = None,
        cache_full: bool = False,
        gpus: list[dict] | None = None,
        model_cache_items: list[dict] | None = None,
        gpu_state_version: int = 0,
        gpu_state_timestamp: str | None = None,
        gpu_state_signature: str | None = None,
    ) -> dict:
        resolved_status, _ = self._resolve_status(
            status=status,
            pinned_bytes=pinned_bytes,
            pinned_ratio=pinned_ratio,
            cache_full=cache_full,
        )
        accepted = _gpu_sync_processor.enqueue_state(
            worker_id=worker_id,
            status=resolved_status,
            pinned_bytes=pinned_bytes,
            pinned_ratio=pinned_ratio,
            cache_full=cache_full,
            gpus=gpus or [],
            model_cache_items=model_cache_items or [],
            gpu_state_version=gpu_state_version,
            gpu_state_timestamp=gpu_state_timestamp,
            gpu_state_signature=gpu_state_signature,
            source="gpu_push",
        )
        if not accepted:
            return {
                "worker_id": worker_id,
                "status": resolved_status,
                "accepted": False,
                "message": "stale_or_queue_full",
                "dispatch": {"code": "NO_TASK", "tasks": [], "trigger": "gpu_push"},
            }
        self._run_dispatch_maintenance()
        _, dispatch = self._dispatch_batch_for_worker(worker_id, trigger="gpu_push")
        return {
            "worker_id": worker_id,
            "status": resolved_status,
            "accepted": True,
            "message": "queued",
            "dispatch": dispatch,
        }

    def gpu_sync_metrics(self) -> dict[str, Any]:
        payload = _gpu_sync_processor.metrics()
        payload.update(get_dispatch_metrics())
        return payload

    def poll(self, worker_id: str) -> dict:
        self._run_recovery_maintenance()
        self._run_dispatch_maintenance()
        worker = self.worker_repo.get_by_worker_id(worker_id)
        _, dispatch = self._dispatch_batch_for_worker(worker_id, trigger="poll")
        recover_tasks: list[dict] = []
        if worker is not None:
            timeout_count = int(getattr(worker, "consecutive_timeout_count", 0) or 0)
            if timeout_count >= 3:
                running_tasks = self.task_repo.get_running_tasks_by_worker(int(worker.id))
                for task in running_tasks:
                    remote_task_id = getattr(task, "remote_task_id", None)
                    if remote_task_id:
                        recover_tasks.append({
                            "task_id": int(task.id),
                            "remote_task_id": remote_task_id,
                            "webapp_id": getattr(task, "webapp_id"),
                        })
        if recover_tasks:
            dispatch["recover_tasks"] = recover_tasks
        return dispatch

    def ack_dispatch(self, worker_id: str, items: list[dict]) -> dict:
        worker = self.worker_repo.get_by_worker_id(worker_id)
        if worker is None:
            raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
        acked = 0
        requeued = 0
        ignored = 0
        max_retry = int(self.settings.api.DISPATCH_PUSH_MAX_RETRY)
        for item in list(items or []):
            task_id = int(item.get("task_id") or 0)
            if task_id <= 0:
                ignored += 1
                continue
            accepted = bool(item.get("accepted", True))
            reason = str(item.get("reason") or "").strip()
            tracked, attempts = _dispatch_tracker.mark_ack(task_id=task_id, worker_id=worker_id, accepted=accepted)
            if not tracked:
                ignored += 1
                continue
            if accepted:
                acked += 1
                continue
            attempts = int(attempts)
            backoff_ms = int(self.settings.worker.DISPATCH_START_RETRY_BASE_MS) * (2 ** max(0, attempts - 1))
            final_failed = attempts >= max_retry
            error_code = "DISPATCH_BACKOFF" if final_failed else "DISPATCH_RETRY"
            reason_text = reason or "worker_rejected_dispatch"
            self.task_repo.requeue_assigned_task(
                task_id=task_id,
                error_code=error_code,
                reason=f"{reason_text};attempt={attempts};backoff_ms={backoff_ms}",
            )
            _dispatch_tracker.clear(task_id=task_id)
            requeued += 1
        return {
            "worker_id": worker_id,
            "acked": acked,
            "requeued": requeued,
            "ignored": ignored,
        }

    def report(
        self,
        worker_id: str,
        task_id: int,
        status: str,
        outputs: list[dict] | None,
        error_code: str | None,
        error_message: str | None,
        node_errors: dict | None,
        progress: int | None,
        remote_task_id: str | None = None,
    ) -> dict:
        worker = self.worker_repo.get_by_worker_id(worker_id)
        if worker is None:
            raise AppError(code="WORKER_NOT_FOUND", message=f"worker {worker_id} not found", status_code=404)
        task = self.task_repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        if task.assigned_worker_id is not None and task.assigned_worker_id != worker.id:
            raise AppError(
                code="TASK_NOT_ASSIGNED_TO_WORKER",
                message="task not assigned to this worker",
                status_code=409,
            )
        updated = self.task_repo.update_report(
            task=task,
            status=status,
            outputs=outputs,
            error_code=error_code,
            error_message=error_message,
            node_errors=node_errors,
            progress=progress,
            task_exec_timeout_sec=self.settings.api.TASK_EXEC_TIMEOUT_SEC,
            remote_task_id=remote_task_id,
        )
        _dispatch_tracker.clear(task_id=int(task.id))

        if status in {"completed", "failed", "cancelled"}:
            self._cleanup_task_input_files(task_id=str(task.id), input_files=task.input_files)

        return {"task_id": str(updated.id), "status": updated.status}

    def _cleanup_task_input_files(self, task_id: str, input_files: list[dict] | None) -> None:
        if not input_files:
            gateway = build_storage_gateway(self.settings)
            return

        gateway = build_storage_gateway(self.settings)
        for item in input_files:
            if not isinstance(item, dict):
                continue
            filename = str(item.get("fileName", "")).strip()
            if not filename:
                continue
            gateway.delete_input(task_id, filename)

    def upload_output(self, task_id: int, filename: str, file: Any) -> dict:
        task = self.task_repo.get_by_id(task_id)
        if task is None:
            raise AppError(code="TASK_NOT_FOUND", message=f"task {task_id} not found", status_code=404)
        gateway = build_storage_gateway(self.settings)
        content = file.file.read()
        from io import BytesIO

        stored = gateway.save_output(str(task_id), filename, BytesIO(content))
        return {
            "filename": stored.filename,
            "size_bytes": stored.size_bytes,
            "sha256": stored.sha256,
        }

    def trigger_dispatch_push(self) -> int:
        pushed = 0
        dispatchable = ws_manager.get_dispatchable_workers()
        self.logger.info(f"trigger_dispatch_push: dispatchable_workers={dispatchable}")
        if not dispatchable:
            return 0
        for worker_id in dispatchable:
            try:
                _, dispatch = self._dispatch_batch_for_worker(worker_id, trigger="ws_push")
                code = dispatch.get("code")
                tasks_count = len(dispatch.get("tasks", []))
                self.logger.info(f"trigger_dispatch_push: worker={worker_id}, code={code}, tasks={tasks_count}")
                if dispatch.get("code") == "OK" and dispatch.get("tasks"):
                    if push_dispatch_to_worker_sync(worker_id, dispatch):
                        pushed += len(dispatch.get("tasks", []))
            except Exception as e:
                self.logger.warning(f"Failed to push dispatch to worker {worker_id}: {e}")
        return pushed

