from typing import Literal


class TaskResourceRepository:
    def __init__(self) -> None:
        self._specs: dict[str, dict] = {}

    def upsert_resource_spec(
        self,
        task_id: str,
        required_models: list[str],
        estimated_vram_mb: int | None,
        required_vram_mb: int | None,
        source: Literal["static_parse", "history", "user_override", "hybrid"],
        workflow_signature: str | None,
    ) -> None:
        self._specs[task_id] = {
            "task_id": task_id,
            "required_models": required_models,
            "estimated_vram_mb": estimated_vram_mb,
            "required_vram_mb": required_vram_mb,
            "source": source,
            "workflow_signature": workflow_signature,
        }

    def get_resource_spec(self, task_id: str) -> dict | None:
        return self._specs.get(task_id)
