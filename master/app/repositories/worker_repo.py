from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from master.app.models.entities import Worker, WorkerGPU, WorkerModelCache
from shared.config import get_settings
from shared.monotonic import get_liveness_tracker
from shared.timezone import ensure_utc8, now_utc


class WorkerRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def register_worker(
        self,
        worker_id: str,
        hostname: str,
        ip: str,
        max_concurrency: int,
        auth_token_hash: str,
        gpus: list[dict],
        input_delivery_mode: str | None = None,
        model_delivery_mode: str | None = None,
    ) -> Worker:
        worker = self.get_by_worker_id(worker_id)
        now = now_utc()
        tracker = get_liveness_tracker()
        if tracker is not None:
            tracker.record_heartbeat(worker_id, now)
        if worker is None:
            worker = Worker(
                worker_id=worker_id,
                hostname=hostname,
                ip=ip,
                max_concurrency=max_concurrency,
                status="online",
                auth_token_hash=auth_token_hash,
                last_heartbeat=now,
                consecutive_timeout_count=0,
                input_delivery_mode=input_delivery_mode,
                model_delivery_mode=model_delivery_mode,
            )
            self.db.add(worker)
            self.db.flush()
        else:
            worker.hostname = hostname
            worker.ip = ip
            worker.max_concurrency = max_concurrency
            worker.status = "online"
            worker.auth_token_hash = auth_token_hash
            worker.last_heartbeat = now
            worker.consecutive_timeout_count = 0
            if input_delivery_mode is not None:
                worker.input_delivery_mode = input_delivery_mode
            if model_delivery_mode is not None:
                worker.model_delivery_mode = model_delivery_mode
            self.db.add(worker)
            self.db.flush()
        existing_gpu_rows = self._existing_gpu_row_map(worker.id)
        self.db.execute(delete(WorkerGPU).where(WorkerGPU.worker_id == worker.id))
        if gpus:
            self.db.add_all(self._build_worker_gpu_rows(worker.id, gpus, existing_gpu_rows, now))
        self.db.commit()
        self.db.refresh(worker)
        return worker

    def get_by_worker_id(self, worker_id: str) -> Worker | None:
        stmt = select(Worker).where(Worker.worker_id == worker_id)
        return self.db.scalar(stmt)

    def list_all_workers(self) -> list[Worker]:
        return list(self.db.scalars(select(Worker)))

    def heartbeat(
        self,
        worker_id: str,
        status: str = "online",
        gpus: list[dict] | None = None,
        model_cache_items: list[dict] | None = None,
        touch_heartbeat: bool = True,
    ) -> Worker | None:
        worker = self.get_by_worker_id(worker_id)
        if worker is None:
            return None
        now = now_utc()
        should_write_db = False
        
        if touch_heartbeat:
            tracker = get_liveness_tracker()
            if tracker is not None:
                heartbeat_count = tracker.record_heartbeat(worker_id, now)
                settings = get_settings()
                db_write_interval = settings.api.HEARTBEAT_DB_WRITE_INTERVAL
                if heartbeat_count % db_write_interval == 0:
                    should_write_db = True
            else:
                should_write_db = True
            
            if should_write_db:
                worker.last_heartbeat = now
                worker.consecutive_timeout_count = 0
        
        old_status = worker.status
        worker.status = status
        if status != old_status:
            should_write_db = True
        
        if should_write_db or gpus is not None or model_cache_items is not None:
            self.db.add(worker)
            if gpus is not None:
                existing_gpu_rows = self._existing_gpu_row_map(worker.id)
                self.db.execute(delete(WorkerGPU).where(WorkerGPU.worker_id == worker.id))
                if gpus:
                    self.db.add_all(self._build_worker_gpu_rows(worker.id, gpus, existing_gpu_rows, now))
            if model_cache_items is not None:
                self.db.execute(delete(WorkerModelCache).where(WorkerModelCache.worker_id == worker.id))
                if model_cache_items:
                    self.db.add_all(self._build_worker_model_cache_rows(worker.id, model_cache_items))
            self.db.commit()
            self.db.refresh(worker)
        return worker

    def touch_liveness(self, worker_id: str) -> Worker | None:
        worker = self.get_by_worker_id(worker_id)
        if worker is None:
            return None
        now = now_utc()
        worker.last_heartbeat = now
        worker.consecutive_timeout_count = 0
        if worker.status == "offline":
            worker.status = "online"
        tracker = get_liveness_tracker()
        if tracker is not None:
            tracker.record_heartbeat(worker_id, now)
        self.db.add(worker)
        self.db.commit()
        self.db.refresh(worker)
        return worker

    def _existing_gpu_row_map(self, worker_row_id: int) -> dict[int, WorkerGPU]:
        rows = self.db.execute(select(WorkerGPU).where(WorkerGPU.worker_id == worker_row_id)).scalars().all()
        return {int(item.gpu_index): item for item in rows}

    def _build_worker_gpu_rows(
        self,
        worker_row_id: int,
        gpus: list[dict],
        existing_gpu_rows: dict[int, WorkerGPU] | None = None,
        now: datetime | None = None,
    ) -> list[WorkerGPU]:
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        start_id = 0
        existing_gpu_rows = existing_gpu_rows or {}
        now = now or now_utc()
        if dialect == "sqlite":
            start_id = int(self.db.scalar(select(func.coalesce(func.max(WorkerGPU.id), 0))) or 0)
        rows: list[WorkerGPU] = []
        for idx, item in enumerate(gpus, start=1):
            gpu_index = int(item["gpu_index"])
            previous_row = existing_gpu_rows.get(gpu_index)
            normal_since = self._parse_datetime(item.get("normal_since"))
            overload_since = self._parse_datetime(item.get("overload_since"))
            is_normal = bool(item.get("is_normal", False))
            is_overloaded = bool(item.get("is_overloaded", False))
            if normal_since is None and previous_row is not None and "normal_since" not in item:
                normal_since = previous_row.normal_since
            if overload_since is None and previous_row is not None and "overload_since" not in item:
                overload_since = previous_row.overload_since
            if "is_normal" not in item and previous_row is not None:
                is_normal = bool(previous_row.is_normal)
            if "is_overloaded" not in item and previous_row is not None:
                is_overloaded = bool(previous_row.is_overloaded)
            kwargs = {
                "worker_id": worker_row_id,
                "gpu_index": gpu_index,
                "gpu_name": item["gpu_name"],
                "gpu_core_count": item.get("gpu_core_count"),
                "total_memory_mb": item["total_memory_mb"],
                "used_memory_mb": item.get("used_memory_mb", 0),
                "utilization_percent": item.get("utilization_percent", 0),
                "temperature_c": item.get("temperature_c"),
                "process_count": int(item.get("process_count", 0) or 0),
                "active_processes": item.get("processes") or [],
                "comfyui_running": bool(item.get("comfyui_running", False)),
                "comfy_queue_task_count": int(item.get("comfy_queue_task_count", 0) or 0),
                "normal_since": normal_since,
                "overload_since": overload_since,
                "is_normal": bool(is_normal),
                "is_overloaded": bool(is_overloaded),
            }
            if dialect == "sqlite":
                kwargs["id"] = start_id + idx
            rows.append(WorkerGPU(**kwargs))
        return rows

    def _build_worker_model_cache_rows(self, worker_row_id: int, items: list[dict]) -> list[WorkerModelCache]:
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        start_id = 0
        if dialect == "sqlite":
            start_id = int(self.db.scalar(select(func.coalesce(func.max(WorkerModelCache.id), 0))) or 0)
        rows: list[WorkerModelCache] = []
        for idx, item in enumerate(items, start=1):
            kwargs = {
                "worker_id": worker_row_id,
                "model_key": str(item.get("model_key", "")).strip(),
                "status": str(item.get("status", "")).strip() or "unknown",
                "ref_count": int(item.get("ref_count", 0) or 0),
                "pin": bool(item.get("pin", False)),
                "size_bytes": item.get("size_bytes"),
                "last_access_at": self._parse_datetime(item.get("last_access_at")),
                "updated_at": now_utc(),
                "source": item.get("source"),
            }
            if dialect == "sqlite":
                kwargs["id"] = start_id + idx
            rows.append(WorkerModelCache(**kwargs))
        return [row for row in rows if row.model_key]

    def _parse_datetime(self, value: object) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return ensure_utc8(value)
        text = str(value).strip()
        if not text:
            return None
        normalized = text.replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        return ensure_utc8(parsed)

    def mark_timeout_offline(self, timeout_sec: int, consecutive_n: int) -> int:
        tracker = get_liveness_tracker()
        workers = list(self.db.scalars(select(Worker)))
        offline_count = 0
        _ = consecutive_n
        for item in workers:
            is_timeout = False
            if tracker is not None:
                is_timeout = tracker.check_timeout(item.worker_id)
            else:
                heartbeat = item.last_heartbeat
                if heartbeat is not None and heartbeat.tzinfo is None:
                    heartbeat = heartbeat.replace(tzinfo=timezone.utc)
                threshold = now_utc() - timedelta(seconds=timeout_sec)
                is_timeout = heartbeat is None or heartbeat < threshold
            if is_timeout:
                item.consecutive_timeout_count = int(item.consecutive_timeout_count or 0) + 1
                if item.status != "offline":
                    offline_count += 1
                item.status = "offline"
                if tracker is not None:
                    tracker.mark_offline(item.worker_id)
            else:
                item.consecutive_timeout_count = 0
                if item.status == "offline":
                    item.status = "online"
                    if tracker is not None:
                        tracker.mark_online(item.worker_id)
            self.db.add(item)
        if workers:
            self.db.commit()
        return offline_count

    def reset_all_task_counts(self) -> int:
        result = self.db.execute(
            Worker.__table__.update().values(current_task_count=0)
        )
        return result.rowcount
