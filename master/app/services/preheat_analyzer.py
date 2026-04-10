from datetime import timedelta

from master.app.schemas.preheat_plan import PreheatPlan
from shared.timezone import now_utc


class PreheatAnalyzer:
    def build_plans(self, window_min: int, limit: int) -> list[PreheatPlan]:
        now = now_utc()
        plans: list[PreheatPlan] = []
        for index in range(limit):
            plans.append(
                PreheatPlan(
                    plan_id=f"plan-{now.timestamp():.0f}-{index}",
                    model_key=f"placeholder/model-{index}",
                    priority=index,
                    target_selector={"worker": "all"},
                    expire_at=now + timedelta(minutes=window_min),
                    reason="bootstrap",
                )
            )
        return plans
