from dataclasses import dataclass
from time import time


@dataclass
class ModelUsageState:
    model_key: str
    ref_count: int
    pin: bool
    lease_expire_at: float | None


class ModelUsageGuard:
    def __init__(self) -> None:
        self._states: dict[str, ModelUsageState] = {}
        self._leases: dict[tuple[str, str], float] = {}

    def acquire_ref(self, model_key: str, task_id: str, lease_sec: int) -> None:
        state = self._states.get(model_key) or ModelUsageState(
            model_key=model_key,
            ref_count=0,
            pin=False,
            lease_expire_at=None,
        )
        state.ref_count += 1
        lease_expire_at = time() + lease_sec
        state.lease_expire_at = lease_expire_at
        self._states[model_key] = state
        self._leases[(model_key, task_id)] = lease_expire_at

    def release_ref(self, model_key: str, task_id: str) -> None:
        state = self._states.get(model_key)
        if state is None:
            return
        self._leases.pop((model_key, task_id), None)
        state.ref_count = max(0, state.ref_count - 1)
        if state.ref_count == 0:
            state.lease_expire_at = None

    def recover_leases(self) -> int:
        now = time()
        expired = 0
        for lease_key, lease_expire_at in list(self._leases.items()):
            if lease_expire_at <= now:
                model_key, task_id = lease_key
                self.release_ref(model_key, task_id)
                expired += 1
        return expired
