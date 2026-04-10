from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from master.app.core.auth import require_worker_token
from master.app.core.responses import ok
from master.app.db.session import get_db
from master.app.schemas.internal_v1 import PreheatPullRequest, PreheatReportRequest
from master.app.services.preheat_service import PreheatService

router = APIRouter(prefix="/internal/v1/preheat", tags=["internal-preheat"])


@router.post("/pull")
def pull_plans(payload: PreheatPullRequest, db: Session = Depends(get_db), _: str = Depends(require_worker_token)):
    plans = PreheatService(db).pull(worker_id=payload.worker_id, limit=payload.limit)
    return ok(plans)


@router.post("/report")
def report_plan(payload: PreheatReportRequest, db: Session = Depends(get_db), _: str = Depends(require_worker_token)):
    data = PreheatService(db).report(plan_id=payload.plan_id, success=payload.success, detail=payload.detail)
    return ok(data)


@router.get("/reports")
def list_reports(
    plan_id: str | None = Query(default=None),
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
    _: str = Depends(require_worker_token),
):
    data = PreheatService(db).list_reports(
        plan_id=plan_id,
        start_at=start_at,
        end_at=end_at,
        page=page,
        page_size=page_size,
    )
    return ok(data)


@router.get("/reports/summary")
def summarize_reports(
    plan_id: str | None = Query(default=None),
    start_at: datetime | None = Query(default=None),
    end_at: datetime | None = Query(default=None),
    db: Session = Depends(get_db),
    _: str = Depends(require_worker_token),
):
    data = PreheatService(db).summarize_reports(
        plan_id=plan_id,
        start_at=start_at,
        end_at=end_at,
    )
    return ok(data)
