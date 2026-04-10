from dataclasses import dataclass
from typing import Literal

VramEstimateSource = Literal["static_parse", "history", "user_override", "hybrid"]


@dataclass
class TaskResourceSpec:
    task_id: str
    required_models: list[str]
    estimated_vram_mb: int
    required_vram_mb: int | None
    vram_estimate_source: VramEstimateSource


class VramEstimator:
    def estimate(
        self,
        workflow_json: dict,
        required_models: list[str],
        user_required_vram_mb: int | None,
    ) -> TaskResourceSpec:
        task_id = str(workflow_json.get("task_id", "pending-task"))
        if user_required_vram_mb is not None:
            return TaskResourceSpec(
                task_id=task_id,
                required_models=required_models,
                estimated_vram_mb=user_required_vram_mb,
                required_vram_mb=user_required_vram_mb,
                vram_estimate_source="user_override",
            )
        base = max(1024, 1024 * max(1, len(required_models)))
        return TaskResourceSpec(
            task_id=task_id,
            required_models=required_models,
            estimated_vram_mb=base,
            required_vram_mb=None,
            vram_estimate_source="static_parse",
        )
