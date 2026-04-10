from collections.abc import Callable

from worker.app.runtime.model_usage_guard import ModelUsageGuard


class CacheEvictor:
    def __init__(self, usage_guard: ModelUsageGuard, candidate_provider: Callable[[], list[str]] | None = None) -> None:
        self.usage_guard = usage_guard
        self.candidate_provider = candidate_provider or (lambda: [])

    def select_candidates(self, max_bytes_to_free: int) -> list[str]:
        _ = max_bytes_to_free
        return list(self.candidate_provider())

    def evict(self, model_key: str) -> bool:
        state = self.usage_guard._states.get(model_key)
        if state is None:
            return False
        if state.ref_count > 0 or state.pin:
            return False
        self.usage_guard._states.pop(model_key, None)
        return True
