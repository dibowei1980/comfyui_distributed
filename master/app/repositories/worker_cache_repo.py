import time
from typing import Literal


class WorkerCacheRepository:
    def __init__(self) -> None:
        self._items: dict[tuple[str, str], dict] = {}

    def upsert_cache_item(
        self,
        worker_id: str,
        model_key: str,
        status: str,
        ref_count: int,
        pin: bool,
        updated_at_ts: int,
        source: Literal["heartbeat", "task_report", "preheat"],
    ) -> None:
        self._items[(worker_id, model_key)] = {
            "worker_id": worker_id,
            "model_key": model_key,
            "status": status,
            "ref_count": ref_count,
            "pin": pin,
            "updated_at_ts": updated_at_ts,
            "source": source,
        }

    def list_fresh_cache_items(self, worker_id: str, stale_sec: int) -> list[dict]:
        now = time.time()
        result: list[dict] = []
        for item in self._items.values():
            if item["worker_id"] != worker_id:
                continue
            if now - item["updated_at_ts"] <= stale_sec:
                result.append(item)
        return result
