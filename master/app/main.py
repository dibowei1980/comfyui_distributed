import asyncio
import contextlib
import hashlib
import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import text

from master.app.api.health import router as health_router
from master.app.api.internal.v1.preheat import router as internal_preheat_router
from master.app.api.internal.v1.worker import router as internal_worker_router
from master.app.api.v1.resource import router as resource_router
from master.app.api.v1.task import router as task_router
from master.app.api.v1.webapp import router as webapp_router
from master.app.core.errors import AppError
from master.app.core.responses import err
from master.app.db.session import SessionLocal, archive_expired_tasks_once, engine
from master.app.repositories.task_repo import TaskRepository
from master.app.repositories.worker_repo import WorkerRepository
from master.app.services.worker_service import update_scheduler_health_metrics
from shared.config import get_settings
from shared.logging import RequestContextMiddleware, init_logging
from shared.monotonic import (
    get_assigned_task_tracker,
    get_liveness_tracker,
    get_task_timeout_tracker,
    init_assigned_task_tracker,
    init_liveness_tracker,
    init_task_timeout_tracker,
)
from shared.timezone import now_utc

settings = get_settings()
init_logging(settings.app.LOG_LEVEL, service="master", env=settings.app.APP_ENV)


def create_app() -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        init_liveness_tracker(
            heartbeat_timeout_sec=int(settings.api.WORKER_HEARTBEAT_TIMEOUT_SEC),
            max_consecutive_misses=int(settings.api.HEARTBEAT_TIMEOUT_CONSECUTIVE_N),
        )
        init_task_timeout_tracker(default_timeout_sec=int(settings.api.TASK_EXEC_TIMEOUT_SEC))
        init_assigned_task_tracker(default_timeout_sec=int(settings.api.ASSIGNED_EXPIRE_SEC))
        
        with SessionLocal() as db:
            worker_repo = WorkerRepository(db)
            task_repo = TaskRepository(db)
            
            workers = worker_repo.list_all_workers()
            liveness_tracker = get_liveness_tracker()
            if liveness_tracker is not None:
                workers_data = [
                    {
                        "worker_id": w.worker_id,
                        "last_heartbeat": w.last_heartbeat,
                        "status": w.status,
                    }
                    for w in workers
                ]
                liveness_tracker.recover_from_db(workers_data)
            
            running_tasks = task_repo.list_running_tasks_with_timeout()
            task_tracker = get_task_timeout_tracker()
            if task_tracker is not None:
                task_tracker.recover_from_db(running_tasks)
            
            assigned_tasks = task_repo.list_assigned_tasks()
            assigned_tracker = get_assigned_task_tracker()
            if assigned_tracker is not None:
                assigned_tracker.recover_from_db(assigned_tasks)
        
        async def loop_recovery() -> None:
            lock_conn = None
            scan_interval_sec = max(5, min(30, int(settings.api.SCHEDULER_SCAN_INTERVAL_SEC)))
            alert_threshold_sec = max(60, int(settings.api.SCHEDULER_STALL_ALERT_SEC))
            last_watchdog_scan = 0.0
            stall_started_at = None
            last_alert_at = None
            lock_key = int.from_bytes(
                hashlib.sha256(b"master-recovery-loop").digest()[:8],
                byteorder="big",
                signed=False,
            )
            lock_key = lock_key & 0x7FFFFFFFFFFFFFFF
            try:
                while True:
                    try:
                        if engine.url.drivername.startswith("postgresql"):
                            if lock_conn is None:
                                candidate = engine.connect()
                                locked = candidate.execute(
                                    text("SELECT pg_try_advisory_lock(:k)"),
                                    {"k": lock_key},
                                ).scalar()
                                if locked:
                                    lock_conn = candidate
                                else:
                                    candidate.close()
                                    await asyncio.sleep(settings.api.RECOVERY_SCAN_INTERVAL_SEC)
                                    continue
                        with SessionLocal() as db:
                            worker_repo = WorkerRepository(db)
                            task_repo = TaskRepository(db)
                            worker_repo.mark_timeout_offline(
                                timeout_sec=settings.api.WORKER_HEARTBEAT_TIMEOUT_SEC,
                                consecutive_n=settings.api.HEARTBEAT_TIMEOUT_CONSECUTIVE_N,
                            )
                            moved_offline = task_repo.recover_offline_tasks(settings.api.REQUEUE_BATCH_SIZE)
                            moved_assigned = task_repo.recover_stuck_assigned_tasks(
                                assigned_expire_sec=settings.api.ASSIGNED_EXPIRE_SEC,
                                batch_size=settings.api.REQUEUE_BATCH_SIZE,
                            )
                            moved_timeout = task_repo.recover_timeout_running_tasks(settings.api.REQUEUE_BATCH_SIZE)
                            moved_cancelling = task_repo.recover_stuck_cancelling_tasks(
                                settings.api.REQUEUE_BATCH_SIZE
                            )
                            moved_total = moved_offline + moved_assigned + moved_timeout + moved_cancelling
                            decayed = task_repo.decay_webapp_heat(
                                decay_factor=settings.scheduling.WEBAPP_HEAT_DECAY_FACTOR,
                                min_score=settings.scheduling.WEBAPP_HEAT_MIN_SCORE,
                            )
                            if moved_total:
                                app.logger.info(
                                    f"recovered {moved_total} tasks",
                                    extra={
                                        "event": "task_recovery",
                                        "moved_total": moved_total,
                                        "moved_offline": moved_offline,
                                        "moved_assigned": moved_assigned,
                                        "moved_timeout": moved_timeout,
                                        "moved_cancelling": moved_cancelling,
                                    },
                                )
                            if decayed:
                                app.logger.info(
                                    f"decayed {decayed} webapp heat rows",
                                    extra={"event": "webapp_heat_decay", "rows": decayed},
                                )
                            now = now_utc()
                            now_ts = now.timestamp()
                            if now_ts - last_watchdog_scan >= scan_interval_sec:
                                snapshot = task_repo.scheduler_health_snapshot(task_id_limit=10, worker_id_limit=10)
                                pending_count = int(snapshot.get("pending_count") or 0)
                                available_worker_count = int(snapshot.get("available_worker_count") or 0)
                                if pending_count > 0 and available_worker_count > 0:
                                    if stall_started_at is None:
                                        stall_started_at = now
                                    stall_duration_seconds = max(0.0, (now - stall_started_at).total_seconds())
                                else:
                                    stall_started_at = None
                                    stall_duration_seconds = 0.0
                                update_scheduler_health_metrics(
                                    snapshot=snapshot,
                                    idle_worker_unassigned_duration_seconds=stall_duration_seconds,
                                )
                                should_alert = (
                                    pending_count > 0
                                    and available_worker_count > 0
                                    and stall_duration_seconds >= float(alert_threshold_sec)
                                    and (
                                        last_alert_at is None
                                        or (now - last_alert_at).total_seconds() >= float(alert_threshold_sec)
                                    )
                                )
                                if should_alert:
                                    app.logger.warning(
                                        "scheduler_stall_alert",
                                        extra={
                                            "event": "scheduler_stall_alert",
                                            "stall_duration_seconds": stall_duration_seconds,
                                            "pending_count": pending_count,
                                            "available_worker_count": available_worker_count,
                                            "pending_task_ids": snapshot.get("pending_task_ids") or [],
                                            "available_worker_ids": snapshot.get("available_worker_ids") or [],
                                            "queue_wait_p99_seconds": snapshot.get("queue_wait_p99_seconds"),
                                        },
                                    )
                                    task_repo.log_scheduler_stall_alert(snapshot, stall_duration_seconds)
                                    db.commit()
                                    last_alert_at = now
                                last_watchdog_scan = now_ts
                    except Exception as exc:
                        app.logger.error(str(exc), extra={"event": "task_recovery_error"})
                        if lock_conn is not None:
                            lock_conn.close()
                            lock_conn = None
                    await asyncio.sleep(settings.api.RECOVERY_SCAN_INTERVAL_SEC)
            finally:
                if lock_conn is not None:
                    lock_conn.close()

        async def loop_archive() -> None:
            while True:
                try:
                    moved = archive_expired_tasks_once(
                        retention_days=settings.db.TASK_ARCHIVE_RETENTION_DAYS,
                        batch_size=settings.db.TASK_ARCHIVE_BATCH_SIZE,
                    )
                    if moved:
                        app.logger.info(f"archived {moved} tasks", extra={"event": "task_archive"})
                except Exception as exc:
                    app.logger.error(str(exc), extra={"event": "task_archive_error"})
                await asyncio.sleep(settings.db.TASK_ARCHIVE_INTERVAL_MIN * 60)

        app.state.archive_task = asyncio.create_task(loop_archive())
        app.state.recovery_task = asyncio.create_task(loop_recovery())
        try:
            yield
        finally:
            recovery_task = getattr(app.state, "recovery_task", None)
            if recovery_task is not None:
                recovery_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await recovery_task
            archive_task = getattr(app.state, "archive_task", None)
            if archive_task is not None:
                archive_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await archive_task

    app = FastAPI(title=settings.app.APP_NAME, lifespan=lifespan)
    app.logger = logging.getLogger("master")
    app.add_middleware(RequestContextMiddleware)
    app.include_router(health_router)
    app.include_router(task_router)
    app.include_router(resource_router)
    app.include_router(webapp_router)
    app.include_router(internal_worker_router)
    app.include_router(internal_preheat_router)

    @app.exception_handler(AppError)
    async def app_error_handler(_: Request, exc: AppError) -> JSONResponse:
        return err(exc.code, exc.message, exc.status_code, node_errors=exc.node_errors)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return err("REQUEST_INVALID", str(exc), 422)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/api/v1/webapp/login-page")

    return app


app = create_app()
