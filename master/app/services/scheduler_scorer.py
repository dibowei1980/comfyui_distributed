from master.app.services.vram_estimator import TaskResourceSpec
from master.app.services.worker_cache_state import WorkerCacheStateStore
from shared.config import get_settings


class SchedulerScorer:
    def __init__(self, cache_store: WorkerCacheStateStore, stale_sec: int = 120) -> None:
        settings = get_settings()
        self.cache_store = cache_store
        self.stale_sec = stale_sec
        self.cache_affinity_weight = float(settings.scheduling.CACHE_AFFINITY_WEIGHT)

    def score(self, task_spec: TaskResourceSpec, worker_id: str) -> float:
        cached_models = set(self.cache_store.get_fresh_models(worker_id, self.stale_sec))
        required = set(task_spec.required_models)
        if not required:
            return 0.0
        hit_count = len(required.intersection(cached_models))
        return (hit_count / len(required)) * self.cache_affinity_weight
