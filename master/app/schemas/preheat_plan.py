from dataclasses import dataclass
from datetime import datetime


@dataclass
class PreheatPlan:
    plan_id: str
    model_key: str
    priority: int
    target_selector: dict
    expire_at: datetime
    reason: str
