import logging
from datetime import datetime

from sqlalchemy.orm import Session

from master.app.repositories.preheat_repo import PreheatRepository
from master.app.services.preheat_analyzer import PreheatAnalyzer
from shared.config import get_settings
from shared.timezone import ensure_utc8, isoformat_utc8, now_utc


class PreheatService:
    def __init__(self, db: Session) -> None:
        self.settings = get_settings()
        self.analyzer = PreheatAnalyzer()
        self.logger = logging.getLogger("master")
        self.repo = PreheatRepository(db)

    def pull(self, worker_id: str, limit: int) -> list[dict]:
        plans = self.analyzer.build_plans(
            window_min=int(self.settings.storage.PREHEAT_ANALYSIS_WINDOW_MIN),
            limit=max(1, int(limit)),
        )
        now = now_utc()
        result: list[dict] = []
        for plan in plans:
            expire_at = ensure_utc8(plan.expire_at)
            if expire_at < now:
                continue
            selector = plan.target_selector if isinstance(plan.target_selector, dict) else {}
            worker_selector = str(selector.get("worker", "all")).strip()
            if worker_selector not in {"all", worker_id}:
                continue
            result.append(
                {
                    "plan_id": plan.plan_id,
                    "model_key": plan.model_key,
                    "priority": int(plan.priority),
                    "target_selector": selector,
                    "expire_at": isoformat_utc8(expire_at),
                    "reason": plan.reason,
                }
            )
        return result

    def report(self, plan_id: str, success: bool, detail: str | None) -> dict:
        row = self.repo.insert_report(plan_id=plan_id, success=success, detail=detail)
        # self.logger.info(
        #     "preheat report",
        #     extra={
        #         "event": "preheat_report",
        #         "plan_id": plan_id,
        #         "success": bool(success),
        #         "detail": detail,
        #     },
        # )
        return {"accepted": True, "plan_id": row.plan_id, "reported_at": isoformat_utc8(row.reported_at)}

    def list_reports(
        self,
        *,
        plan_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
        page: int,
        page_size: int,
    ) -> dict:
        rows, total = self.repo.list_reports(
            plan_id=plan_id.strip() if isinstance(plan_id, str) and plan_id.strip() else None,
            start_at=start_at,
            end_at=end_at,
            page=page,
            page_size=page_size,
        )
        return {
            "page": page,
            "page_size": page_size,
            "total": total,
            "items": [
                {
                    "id": int(item.id),
                    "plan_id": item.plan_id,
                    "success": bool(item.success),
                    "detail": item.detail,
                    "reported_at": isoformat_utc8(item.reported_at),
                }
                for item in rows
            ],
        }

    def summarize_reports(
        self,
        *,
        plan_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> dict:
        normalized_plan_id = plan_id.strip() if isinstance(plan_id, str) and plan_id.strip() else None
        total, success_count, failed_count, latest_failed = self.repo.summarize_reports(
            plan_id=normalized_plan_id,
            start_at=start_at,
            end_at=end_at,
        )
        success_rate = float(success_count / total) if total > 0 else 0.0
        latest_failed_item = None
        if latest_failed is not None:
            latest_failed_item = {
                "id": int(latest_failed.id),
                "plan_id": latest_failed.plan_id,
                "detail": latest_failed.detail,
                "reported_at": isoformat_utc8(latest_failed.reported_at),
            }
        return {
            "success_rate": success_rate,
            "failed_count": failed_count,
            "latest_failed": latest_failed_item,
        }
