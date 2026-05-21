import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from master.app.core.responses import ok
from master.app.core.ws_manager import ws_manager
from master.app.db.session import get_db
from master.app.models.entities import SchedulingLog, Task, WebappWorkflow, Worker, WorkerGPU, WorkerModelCache
from master.app.services.worker_service import (
    get_dispatch_metrics,
    get_gpu_sync_metrics,
    get_scheduler_health_metrics,
)
from shared.config import get_settings
from shared.monotonic import get_liveness_tracker
from shared.timezone import ensure_utc8, isoformat_utc8, now_utc, parse_datetime_utc8

router = APIRouter(tags=["scheduler"])


def _normalize_display_time(value: dt.datetime | None) -> dt.datetime | None:
    return ensure_utc8(value)


@router.get("/scheduler/overview")
def scheduler_overview(
    limit: int = 60,
    db: Session = Depends(get_db),
):
    settings = get_settings()
    safe_limit = max(20, min(200, int(limit)))
    now = now_utc()
    status_rows = db.execute(select(Task.status, func.count(Task.id)).group_by(Task.status)).all()
    task_status_counts: dict[str, int] = {}
    for status, count in status_rows:
        key = str(status or "").strip() or "unknown"
        task_status_counts[key] = int(count or 0)
    active_task_rows = db.execute(
        select(Task.assigned_worker_id, Task.status, func.count(Task.id))
        .where(
            Task.assigned_worker_id.is_not(None),
            Task.status.in_(["assigned", "running", "cancelling"]),
        )
        .group_by(Task.assigned_worker_id, Task.status)
    ).all()
    active_task_count_by_worker: dict[int, int] = {}
    running_task_count_by_worker: dict[int, int] = {}
    active_task_status_counts_by_worker: dict[int, dict[str, int]] = {}
    for worker_row_id, status, count in active_task_rows:
        if worker_row_id is None:
            continue
        worker_key = int(worker_row_id)
        task_count = int(count or 0)
        status_key = str(status or "").strip() or "unknown"
        active_task_count_by_worker[worker_key] = active_task_count_by_worker.get(worker_key, 0) + task_count
        if status_key == "running":
            running_task_count_by_worker[worker_key] = running_task_count_by_worker.get(worker_key, 0) + task_count
        worker_status_counts = active_task_status_counts_by_worker.setdefault(worker_key, {})
        worker_status_counts[status_key] = worker_status_counts.get(status_key, 0) + task_count
    worker_rows = list(db.scalars(select(Worker).order_by(Worker.worker_id.asc())))
    recent_rows = list(db.scalars(select(Task).order_by(Task.created_at.desc()).limit(safe_limit)))
    recent_log_rows = list(db.scalars(select(SchedulingLog).order_by(SchedulingLog.id.desc()).limit(20)))
    worker_row_ids = [int(item.id) for item in worker_rows]
    worker_gpu_rows: list[WorkerGPU] = []
    worker_cache_rows: list[WorkerModelCache] = []
    webapp_name_by_id: dict[str, str] = {}
    webapp_ids = {
        str(item.last_webapp_id).strip()
        for item in worker_rows
        if str(item.last_webapp_id or "").strip()
    }
    webapp_ids.update(str(item.webapp_id).strip() for item in recent_rows if str(item.webapp_id or "").strip())
    webapp_ids.update(str(item.webapp_id).strip() for item in recent_log_rows if str(item.webapp_id or "").strip())
    if worker_row_ids:
        worker_gpu_rows = list(
            db.execute(
                select(WorkerGPU)
                .where(WorkerGPU.worker_id.in_(worker_row_ids))
                .order_by(WorkerGPU.worker_id, WorkerGPU.gpu_index)
            ).scalars().all()
        )
        worker_cache_rows = list(
            db.execute(
                select(WorkerModelCache).where(WorkerModelCache.worker_id.in_(worker_row_ids))
            ).scalars().all()
        )
    if webapp_ids:
        webapp_rows = db.execute(
            select(WebappWorkflow.webapp_id, WebappWorkflow.name).where(
                WebappWorkflow.webapp_id.in_(sorted(webapp_ids))
            )
        ).all()
        webapp_name_by_id = {str(row.webapp_id): str(row.name or row.webapp_id) for row in webapp_rows}
    gpu_by_worker: dict[int, list[WorkerGPU]] = {}
    for row in worker_gpu_rows:
        gpu_by_worker.setdefault(int(row.worker_id), []).append(row)
    cache_count_by_worker: dict[int, int] = {}
    cache_bytes_by_worker: dict[int, int] = {}
    for row in worker_cache_rows:
        worker_key = int(row.worker_id)
        cache_count_by_worker[worker_key] = cache_count_by_worker.get(worker_key, 0) + 1
        cache_bytes_by_worker[worker_key] = cache_bytes_by_worker.get(worker_key, 0) + int(row.size_bytes or 0)
    workers_payload = []
    online_workers = 0
    busy_workers = 0
    timeout_sec = int(settings.api.WORKER_HEARTBEAT_TIMEOUT_SEC)
    normal_utilization_percent = int(settings.scheduling.GPU_NORMAL_UTILIZATION_PERCENT)
    normal_sustained_sec = int(settings.scheduling.GPU_NORMAL_SUSTAINED_SEC)
    overload_memory_usage_percent = float(settings.scheduling.GPU_OVERLOAD_MEMORY_USAGE_PERCENT)
    overload_utilization_percent = int(settings.scheduling.GPU_OVERLOAD_UTILIZATION_PERCENT)
    overload_sustained_sec = int(settings.scheduling.GPU_OVERLOAD_SUSTAINED_SEC)

    def build_gpu_payload(gpu: WorkerGPU) -> dict:
        total_memory_mb = int(gpu.total_memory_mb or 0)
        used_memory_mb = int(gpu.used_memory_mb or 0)
        utilization_percent = int(gpu.utilization_percent or 0)
        normal_since = _normalize_display_time(gpu.normal_since)
        overload_since = _normalize_display_time(gpu.overload_since)
        is_normal = bool(gpu.is_normal)
        is_overloaded = bool(gpu.is_overloaded)
        normal_duration_sec = (
            max(0, int((now - normal_since).total_seconds()))
            if normal_since is not None
            else 0
        )
        overload_duration_sec = (
            max(0, int((now - overload_since).total_seconds()))
            if overload_since is not None
            else 0
        )
        comfyui_running = bool(gpu.comfyui_running)
        comfy_queue_task_count = int(gpu.comfy_queue_task_count or 0)
        has_queued_tasks = comfyui_running and comfy_queue_task_count >= 1
        return {
            "gpu_index": int(gpu.gpu_index),
            "gpu_name": gpu.gpu_name,
            "gpu_core_count": int(gpu.gpu_core_count) if gpu.gpu_core_count is not None else None,
            "total_memory_mb": total_memory_mb,
            "used_memory_mb": used_memory_mb,
            "utilization_percent": utilization_percent,
            "temperature_c": gpu.temperature_c,
            "process_count": int(gpu.process_count or 0),
            "processes": gpu.active_processes or [],
            "comfyui_running": comfyui_running,
            "comfy_queue_task_count": comfy_queue_task_count,
            "has_queued_tasks": has_queued_tasks,
            "normal_since": isoformat_utc8(normal_since) if normal_since is not None else None,
            "normal_duration_sec": normal_duration_sec,
            "is_normal": is_normal,
            "overload_since": isoformat_utc8(overload_since) if overload_since is not None else None,
            "overload_duration_sec": overload_duration_sec,
            "is_overloaded": is_overloaded,
        }

    def build_gpu_payload_from_dict(gpu: dict) -> dict:
        total_memory_mb = int(gpu.get("total_memory_mb") or 0)
        used_memory_mb = int(gpu.get("used_memory_mb") or 0)
        utilization_percent = int(gpu.get("utilization_percent") or 0)
        normal_since_raw = gpu.get("normal_since")
        overload_since_raw = gpu.get("overload_since")
        normal_since = parse_datetime_utc8(normal_since_raw)
        overload_since = parse_datetime_utc8(overload_since_raw)
        is_normal = bool(gpu.get("is_normal"))
        is_overloaded = bool(gpu.get("is_overloaded"))
        normal_duration_sec = (
            max(0, int((now - normal_since).total_seconds()))
            if normal_since is not None
            else 0
        )
        overload_duration_sec = (
            max(0, int((now - overload_since).total_seconds()))
            if overload_since is not None
            else 0
        )
        comfyui_running = bool(gpu.get("comfyui_running"))
        comfy_queue_task_count = int(gpu.get("comfy_queue_task_count") or 0)
        has_queued_tasks = comfyui_running and comfy_queue_task_count >= 1
        return {
            "gpu_index": int(gpu.get("gpu_index") or 0),
            "gpu_name": gpu.get("gpu_name") or "",
            "gpu_core_count": int(gpu["gpu_core_count"]) if gpu.get("gpu_core_count") is not None else None,
            "total_memory_mb": total_memory_mb,
            "used_memory_mb": used_memory_mb,
            "utilization_percent": utilization_percent,
            "temperature_c": gpu.get("temperature_c"),
            "process_count": int(gpu.get("process_count") or 0),
            "processes": gpu.get("processes") or [],
            "comfyui_running": comfyui_running,
            "comfy_queue_task_count": comfy_queue_task_count,
            "has_queued_tasks": has_queued_tasks,
            "normal_since": isoformat_utc8(normal_since) if normal_since is not None else None,
            "normal_duration_sec": normal_duration_sec,
            "is_normal": is_normal,
            "overload_since": isoformat_utc8(overload_since) if overload_since is not None else None,
            "overload_duration_sec": overload_duration_sec,
            "is_overloaded": is_overloaded,
        }

    tracker = get_liveness_tracker()
    for item in worker_rows:
        heartbeat_delay_sec: int | None = None
        tracker_elapsed: float | None = None
        if tracker is not None:
            tracker_elapsed = tracker.get_elapsed_seconds(item.worker_id)
            if tracker_elapsed is not None:
                heartbeat_delay_sec = max(0, int(tracker_elapsed))
        if heartbeat_delay_sec is None and item.last_heartbeat is not None:
            hb_utc = item.last_heartbeat
            if hb_utc.tzinfo is None:
                hb_utc = hb_utc.replace(tzinfo=dt.timezone.utc)
            now_utc_aware = now
            if now_utc_aware.tzinfo is None:
                now_utc_aware = now_utc_aware.replace(tzinfo=dt.timezone.utc)
            heartbeat_delay_sec = max(0, int((now_utc_aware - hb_utc).total_seconds()))
        heartbeat_timed_out = heartbeat_delay_sec is not None and heartbeat_delay_sec > timeout_sec
        display_status = (
            "offline"
            if str(item.status) == "online" and heartbeat_timed_out
            else str(item.status)
        )
        if display_status == "online":
            online_workers += 1
        worker_row_id = int(item.id)
        active_task_count = active_task_count_by_worker.get(worker_row_id, 0)
        running_task_count = running_task_count_by_worker.get(worker_row_id, 0)
        mem_state = ws_manager.get_state_object(item.worker_id)
        if mem_state is not None:
            display_task_count = mem_state.current_task_count
            mem_gpus = mem_state.gpus if mem_state.gpus else None
        else:
            display_task_count = max(int(item.current_task_count or 0), active_task_count)
            mem_gpus = None
        if mem_gpus:
            gpu_payloads = [build_gpu_payload_from_dict(gpu) for gpu in mem_gpus]
            gpu_total_memory = sum(int(gpu.get("total_memory_mb") or 0) for gpu in mem_gpus)
        else:
            gpu_payloads = [build_gpu_payload(gpu) for gpu in gpu_by_worker.get(worker_row_id, [])]
            gpu_total_memory = sum(
                int(gpu.total_memory_mb or 0)
                for gpu in gpu_by_worker.get(worker_row_id, [])
            )
        if display_task_count > 0:
            busy_workers += 1
        workers_payload.append(
            {
                "worker_id": item.worker_id,
                "hostname": item.hostname,
                "ip": item.ip,
                "status": display_status,
                "current_task_count": display_task_count,
                "reported_task_count": int(item.current_task_count or 0),
                "active_task_count": active_task_count,
                "running_task_count": running_task_count,
                "active_task_status_counts": active_task_status_counts_by_worker.get(worker_row_id, {}),
                "max_concurrency": int(item.max_concurrency or 0),
                "last_webapp_id": item.last_webapp_id,
                "last_webapp_name": webapp_name_by_id.get(
                    str(item.last_webapp_id),
                    str(item.last_webapp_id),
                )
                if item.last_webapp_id
                else None,
                "heartbeat_delay_sec": heartbeat_delay_sec,
                "heartbeat_timeout_sec": timeout_sec,
                "tracker_elapsed_sec": int(tracker_elapsed) if tracker_elapsed is not None else None,
                "cache_model_count": cache_count_by_worker.get(worker_row_id, 0),
                "cache_total_bytes": cache_bytes_by_worker.get(worker_row_id, 0),
                "gpus": gpu_payloads,
                "gpu_total_memory_mb": gpu_total_memory,
                "input_delivery_mode": item.input_delivery_mode,
                "model_delivery_mode": item.model_delivery_mode,
            }
        )
    recent_tasks = []
    for task in recent_rows:
        created = _normalize_display_time(task.created_at)
        recent_tasks.append(
            {
                "task_id": str(task.id),
                "status": task.status,
                "priority": int(task.priority or 0),
                "webapp_id": task.webapp_id,
                "webapp_name": webapp_name_by_id.get(str(task.webapp_id), task.webapp_id) if task.webapp_id else None,
                "retry_count": int(task.retry_count or 0),
                "max_retries": int(task.max_retries or 0),
                "schedule_attempt": int(task.schedule_attempt or 0),
                "progress": task.progress,
                "assigned_worker_id": int(task.assigned_worker_id) if task.assigned_worker_id is not None else None,
                "created_at": isoformat_utc8(created) if created is not None else "",
            }
        )
    worker_id_by_row_id = {int(item.id): str(item.worker_id) for item in worker_rows}
    recent_scheduling_logs = [
        {
            "log_id": str(item.id),
            "level": item.level,
            "event": item.event,
            "decision_reason": item.decision_reason,
            "task_id": str(item.task_id) if item.task_id is not None else None,
            "worker_id": worker_id_by_row_id.get(int(item.worker_id)) if item.worker_id is not None else None,
            "webapp_id": item.webapp_id,
            "webapp_name": webapp_name_by_id.get(str(item.webapp_id), item.webapp_id) if item.webapp_id else None,
            "detail": item.detail if isinstance(item.detail, dict) else {},
            "created_at": (
                isoformat_utc8(_normalize_display_time(item.created_at))
                if item.created_at is not None
                else ""
            ),
        }
        for item in recent_log_rows
    ]
    total_tasks = sum(task_status_counts.values())
    return ok(
        {
            "summary": {
                "total_tasks": total_tasks,
                "task_status_counts": task_status_counts,
                "total_workers": len(worker_rows),
                "online_workers": online_workers,
                "busy_workers": busy_workers,
                "gpu_memory_insufficient_threshold_gb": float(
                    settings.scheduling.GPU_MEMORY_INSUFFICIENT_THRESHOLD_GB
                ),
                "gpu_normal_utilization_percent": normal_utilization_percent,
                "gpu_normal_sustained_sec": normal_sustained_sec,
                "gpu_overload_memory_usage_percent": overload_memory_usage_percent,
                "gpu_overload_utilization_percent": overload_utilization_percent,
                "gpu_overload_sustained_sec": overload_sustained_sec,
                "gpu_sync_metrics": get_gpu_sync_metrics(),
                "dispatch_metrics": get_dispatch_metrics(),
                "scheduler_health_metrics": get_scheduler_health_metrics(),
            },
            "workers": workers_payload,
            "recent_tasks": recent_tasks,
            "recent_scheduling_logs": recent_scheduling_logs,
            "generated_at": isoformat_utc8(now),
        }
    )
