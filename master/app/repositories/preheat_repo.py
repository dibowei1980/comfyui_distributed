from datetime import datetime

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from master.app.models.entities import PreheatReport
from shared.timezone import now_utc


class PreheatRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def insert_report(self, plan_id: str, success: bool, detail: str | None) -> PreheatReport:
        dialect = self.db.bind.dialect.name if self.db.bind is not None else ""
        row = PreheatReport(
            plan_id=plan_id,
            success=bool(success),
            detail=detail,
            reported_at=now_utc(),
        )
        if dialect == "sqlite":
            row.id = int(self.db.scalar(select(func.coalesce(func.max(PreheatReport.id), 0))) or 0) + 1
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def list_reports(
        self,
        *,
        plan_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
        page: int,
        page_size: int,
    ) -> tuple[list[PreheatReport], int]:
        stmt = select(PreheatReport)
        count_stmt = select(func.count()).select_from(PreheatReport)
        if plan_id:
            stmt = stmt.where(PreheatReport.plan_id == plan_id)
            count_stmt = count_stmt.where(PreheatReport.plan_id == plan_id)
        if start_at is not None:
            stmt = stmt.where(PreheatReport.reported_at >= start_at)
            count_stmt = count_stmt.where(PreheatReport.reported_at >= start_at)
        if end_at is not None:
            stmt = stmt.where(PreheatReport.reported_at <= end_at)
            count_stmt = count_stmt.where(PreheatReport.reported_at <= end_at)
        stmt = stmt.order_by(PreheatReport.reported_at.desc(), PreheatReport.id.desc())
        offset = (max(1, int(page)) - 1) * max(1, int(page_size))
        rows = list(self.db.scalars(stmt.offset(offset).limit(max(1, int(page_size)))))
        total = int(self.db.scalar(count_stmt) or 0)
        return rows, total

    def summarize_reports(
        self,
        *,
        plan_id: str | None,
        start_at: datetime | None,
        end_at: datetime | None,
    ) -> tuple[int, int, int, PreheatReport | None]:
        stmt = select(
            func.count(PreheatReport.id),
            func.sum(case((PreheatReport.success.is_(True), 1), else_=0)),
            func.sum(case((PreheatReport.success.is_(False), 1), else_=0)),
        )
        if plan_id:
            stmt = stmt.where(PreheatReport.plan_id == plan_id)
        if start_at is not None:
            stmt = stmt.where(PreheatReport.reported_at >= start_at)
        if end_at is not None:
            stmt = stmt.where(PreheatReport.reported_at <= end_at)
        row = self.db.execute(stmt).fetchone()
        total = int(row[0] or 0) if row is not None else 0
        success_count = int(row[1] or 0) if row is not None else 0
        failed_count = int(row[2] or 0) if row is not None else 0

        latest_failed_stmt = select(PreheatReport).where(PreheatReport.success.is_(False))
        if plan_id:
            latest_failed_stmt = latest_failed_stmt.where(PreheatReport.plan_id == plan_id)
        if start_at is not None:
            latest_failed_stmt = latest_failed_stmt.where(PreheatReport.reported_at >= start_at)
        if end_at is not None:
            latest_failed_stmt = latest_failed_stmt.where(PreheatReport.reported_at <= end_at)
        latest_failed_stmt = latest_failed_stmt.order_by(PreheatReport.reported_at.desc(), PreheatReport.id.desc())
        latest_failed = self.db.scalar(latest_failed_stmt.limit(1))
        return total, success_count, failed_count, latest_failed
