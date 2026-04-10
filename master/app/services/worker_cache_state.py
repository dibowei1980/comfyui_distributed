import time


class WorkerCacheStateStore:
    def __init__(self) -> None:
        self._items: dict[str, tuple[list[str], int]] = {}

    def upsert_heartbeat_snapshot(self, worker_id: str, models: list[str], updated_at_ts: int) -> None:
        self._items[worker_id] = (models, updated_at_ts)

    def get_fresh_models(self, worker_id: str, stale_sec: int) -> list[str]:
        snapshot = self._items.get(worker_id)
        if snapshot is None:
            return []
        models, updated_at_ts = snapshot
        now = time.time()
        if now - updated_at_ts > stale_sec:
            return []
        return models
