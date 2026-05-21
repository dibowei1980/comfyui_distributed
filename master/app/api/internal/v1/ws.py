import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy.exc import OperationalError

from master.app.core.ws_manager import ws_manager
from master.app.db.session import SessionLocal
from master.app.repositories.task_repo import TaskRepository
from master.app.repositories.worker_repo import WorkerRepository
from master.app.services.worker_service import WorkerService, _gpu_sync_processor
from shared.config import get_settings
from shared.monotonic import get_liveness_tracker
from shared.timezone import now_utc

router = APIRouter(prefix="/internal/v1", tags=["websocket"])
logger = logging.getLogger("master.ws")


async def verify_worker_token(token: str) -> str | None:
    settings = get_settings()
    expected = settings.security.WORKER_TOKEN
    if not expected or token != expected:
        return None
    return "verified"


async def get_worker_recover_tasks(worker_id: str) -> list[dict]:
    try:
        with SessionLocal() as db:
            worker_repo = WorkerRepository(db)
            task_repo = TaskRepository(db)
            worker = worker_repo.get_by_worker_id(worker_id)
            if worker is None:
                return []
            running_tasks = task_repo.get_running_tasks_by_worker(int(worker.id))
            recover_tasks = []
            for task in running_tasks:
                remote_task_id = getattr(task, "remote_task_id", None)
                if remote_task_id:
                    recover_tasks.append({
                        "task_id": int(task.id),
                        "remote_task_id": remote_task_id,
                        "webapp_id": getattr(task, "webapp_id"),
                    })
            return recover_tasks
    except Exception as e:
        logger.warning(f"Failed to get recover tasks for worker {worker_id}: {e}")
        return []


def _update_worker_liveness(worker_id: str, status: str = "online") -> None:
    try:
        tracker = get_liveness_tracker()
        now = now_utc()
        should_write_db = False
        
        if tracker is not None:
            heartbeat_count = tracker.record_heartbeat(worker_id, now)
            settings = get_settings()
            db_write_interval = settings.api.HEARTBEAT_DB_WRITE_INTERVAL
            if heartbeat_count % db_write_interval == 0:
                should_write_db = True
        else:
            should_write_db = True
        
        if should_write_db:
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    with SessionLocal() as db:
                        worker_repo = WorkerRepository(db)
                        worker = worker_repo.get_by_worker_id(worker_id)
                        if worker is not None:
                            worker.last_heartbeat = now
                            worker.consecutive_timeout_count = 0
                            if worker.status == "offline":
                                worker.status = status
                            db.add(worker)
                            db.commit()
                    break
                except OperationalError as e:
                    if "database is locked" in str(e) and attempt < max_retries - 1:
                        time.sleep(0.1 * (attempt + 1))
                        continue
                    raise
    except Exception as e:
        logger.warning(f"Failed to update worker liveness for {worker_id}: {e}")


def _trigger_dispatch_for_worker(worker_id: str) -> None:
    try:
        state = ws_manager.get_state_object(worker_id)
        if state is None or not state.can_dispatch():
            return
        with SessionLocal() as db:
            service = WorkerService(db)
            _, dispatch = service._dispatch_batch_for_worker(worker_id, trigger="ws_push")
            if dispatch.get("code") == "OK" and dispatch.get("tasks"):
                from master.app.core.ws_manager import push_dispatch_to_worker_sync
                push_dispatch_to_worker_sync(worker_id, dispatch)
    except Exception as e:
        logger.warning(f"Failed to trigger dispatch for worker {worker_id}: {e}")


@router.websocket("/worker/ws")
async def worker_websocket(websocket: WebSocket):
    worker_id = websocket.query_params.get("worker_id", "")
    token = websocket.query_params.get("token", "")

    verified = await verify_worker_token(token)
    if not verified:
        await websocket.close(code=4001, reason="Unauthorized")
        return

    if not worker_id:
        await websocket.close(code=4002, reason="Missing worker_id")
        return

    await ws_manager.connect(worker_id, websocket)

    try:
        recover_tasks = await get_worker_recover_tasks(worker_id)
        if recover_tasks:
            await websocket.send_json({
                "type": "recover",
                "data": {"recover_tasks": recover_tasks},
            })
            logger.info(f"Sent {len(recover_tasks)} recover tasks to worker {worker_id}")

        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=30.0)
                if data == "ping":
                    await websocket.send_text("pong")
                    _update_worker_liveness(worker_id)
                    continue
                try:
                    msg = json.loads(data)
                    msg_type = msg.get("type")
                    msg_data = msg.get("data", {})
                    if msg_type == "state_report":
                        ws_manager.update_state(worker_id, msg_data)
                        _update_worker_liveness(worker_id, msg_data.get("status", "online"))
                        gpus = msg_data.get("gpus") if isinstance(msg_data, dict) else None
                        if isinstance(gpus, list):
                            _gpu_sync_processor.enqueue_state(
                                worker_id=worker_id,
                                status=msg_data.get("status", "online"),
                                pinned_bytes=int(msg_data.get("pinned_bytes") or 0),
                                pinned_ratio=msg_data.get("pinned_ratio"),
                                cache_full=bool(msg_data.get("cache_full")),
                                gpus=gpus,
                                model_cache_items=msg_data.get("model_cache_items") or [],
                                gpu_state_version=int(msg_data.get("gpu_state_version") or 0),
                                gpu_state_timestamp=msg_data.get("gpu_state_timestamp"),
                                gpu_state_signature=msg_data.get("gpu_state_signature"),
                                source="ws_state_report",
                            )
                        _trigger_dispatch_for_worker(worker_id)
                except json.JSONDecodeError:
                    pass
            except asyncio.TimeoutError:
                pass
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.warning(f"WebSocket error for worker {worker_id}: {e}")
    finally:
        await ws_manager.disconnect(worker_id)
