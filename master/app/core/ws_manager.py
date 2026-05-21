import asyncio
import json
import logging
import time
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger("master.ws")


class WorkerState:
    def __init__(self, worker_id: str) -> None:
        self.worker_id = worker_id
        self.status: str = "online"
        self.gpus: list[dict] = []
        self.model_cache_items: int = 0
        self.pinned_bytes: int = 0
        self.pinned_ratio: float = 0.0
        self.cache_full: bool = False
        self.current_task_count: int = 0
        self.max_concurrency: int = 1
        self.input_delivery_mode: str = "nodeinfo_base64"
        self.model_delivery_mode: str = "nodeinfo_base64"
        self.last_update: float = time.time()

    def update(self, data: dict) -> None:
        if "status" in data:
            self.status = data["status"]
        if "gpus" in data:
            self.gpus = data["gpus"]
        if "model_cache_items" in data:
            self.model_cache_items = data["model_cache_items"]
        if "pinned_bytes" in data:
            self.pinned_bytes = data["pinned_bytes"]
        if "pinned_ratio" in data:
            self.pinned_ratio = data["pinned_ratio"]
        if "cache_full" in data:
            self.cache_full = data["cache_full"]
        if "current_task_count" in data:
            self.current_task_count = data["current_task_count"]
        if "max_concurrency" in data:
            self.max_concurrency = data["max_concurrency"]
        if "input_delivery_mode" in data:
            self.input_delivery_mode = data["input_delivery_mode"]
        if "model_delivery_mode" in data:
            self.model_delivery_mode = data["model_delivery_mode"]
        self.last_update = time.time()

    def to_dict(self) -> dict:
        return {
            "worker_id": self.worker_id,
            "status": self.status,
            "gpus": self.gpus,
            "model_cache_items": self.model_cache_items,
            "pinned_bytes": self.pinned_bytes,
            "pinned_ratio": self.pinned_ratio,
            "cache_full": self.cache_full,
            "current_task_count": self.current_task_count,
            "max_concurrency": self.max_concurrency,
            "input_delivery_mode": self.input_delivery_mode,
            "model_delivery_mode": self.model_delivery_mode,
            "last_update": self.last_update,
        }

    def get_capacity(self) -> int:
        return max(0, self.max_concurrency - self.current_task_count)

    def can_dispatch(self) -> bool:
        if self.status == "cache_blocked":
            return False
        if self.status != "online":
            return False
        return self.get_capacity() > 0


class WorkerConnection:
    def __init__(self, worker_id: str, websocket: WebSocket) -> None:
        self.worker_id = worker_id
        self.websocket = websocket
        self._lock = asyncio.Lock()

    async def send(self, message: dict) -> bool:
        try:
            async with self._lock:
                await self.websocket.send_json(message)
            return True
        except Exception as e:
            logger.warning(f"WebSocket send failed for worker {self.worker_id}: {e}")
            return False


class WorkerWebSocketManager:
    def __init__(self) -> None:
        self._connections: dict[str, WorkerConnection] = {}
        self._states: dict[str, WorkerState] = {}
        self._lock = asyncio.Lock()

    async def connect(self, worker_id: str, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            if worker_id in self._connections:
                old_conn = self._connections[worker_id]
                try:
                    await old_conn.websocket.close()
                except Exception:
                    pass
            self._connections[worker_id] = WorkerConnection(worker_id, websocket)
            if worker_id not in self._states:
                self._states[worker_id] = WorkerState(worker_id)
            else:
                self._states[worker_id].current_task_count = 0
        logger.info(f"Worker WebSocket connected: {worker_id}")

    async def disconnect(self, worker_id: str) -> None:
        async with self._lock:
            self._connections.pop(worker_id, None)
            if worker_id in self._states:
                self._states[worker_id].status = "offline"
        logger.info(f"Worker WebSocket disconnected: {worker_id}")

    def is_connected(self, worker_id: str) -> bool:
        return worker_id in self._connections

    def init_state(self, worker_id: str, max_concurrency: int = 1, input_delivery_mode: str = "nodeinfo_base64", model_delivery_mode: str = "nodeinfo_base64") -> None:
        if worker_id not in self._states:
            self._states[worker_id] = WorkerState(worker_id)
        state = self._states[worker_id]
        state.max_concurrency = max_concurrency
        state.input_delivery_mode = input_delivery_mode
        state.model_delivery_mode = model_delivery_mode

    def update_state(self, worker_id: str, data: dict) -> None:
        state = self._states.get(worker_id)
        if state:
            state.update(data)

    def get_state(self, worker_id: str) -> dict | None:
        state = self._states.get(worker_id)
        return state.to_dict() if state else None

    def get_state_object(self, worker_id: str) -> WorkerState | None:
        return self._states.get(worker_id)

    def get_all_states(self) -> dict[str, dict]:
        return {wid: state.to_dict() for wid, state in self._states.items()}

    def get_dispatchable_workers(self) -> list[str]:
        return [
            wid for wid, state in self._states.items()
            if wid in self._connections and state.can_dispatch()
        ]

    async def send_to_worker(self, worker_id: str, message: dict) -> bool:
        conn = self._connections.get(worker_id)
        if not conn:
            return False
        return await conn.send(message)

    async def broadcast(self, message: dict) -> int:
        success_count = 0
        for conn in list(self._connections.values()):
            if await conn.send(message):
                success_count += 1
        return success_count

    def connected_workers(self) -> list[str]:
        return list(self._connections.keys())


ws_manager = WorkerWebSocketManager()

_main_loop: asyncio.AbstractEventLoop | None = None


def set_main_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    global _main_loop
    _main_loop = loop


def get_main_loop() -> asyncio.AbstractEventLoop | None:
    global _main_loop
    if _main_loop is not None and not _main_loop.is_closed():
        return _main_loop
    try:
        loop = asyncio.get_running_loop()
        return loop
    except RuntimeError:
        pass
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            return loop
    except RuntimeError:
        pass
    return None


def push_dispatch_to_worker_sync(worker_id: str, dispatch: dict) -> bool:
    if not ws_manager.is_connected(worker_id):
        logger.warning(f"push_dispatch_to_worker_sync: worker {worker_id} not connected")
        return False
    try:
        loop = get_main_loop()
        if loop is None:
            logger.warning(f"push_dispatch_to_worker_sync: no event loop available")
            return False
        if loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                ws_manager.send_to_worker(worker_id, {"type": "dispatch", "data": dispatch}),
                loop
            )
            result = future.result(timeout=5.0)
            if result:
                logger.info(f"push_dispatch_to_worker_sync: dispatched to {worker_id}, tasks={len(dispatch.get('tasks', []))}")
            return result
        else:
            result = loop.run_until_complete(ws_manager.send_to_worker(worker_id, {"type": "dispatch", "data": dispatch}))
            if result:
                logger.info(f"push_dispatch_to_worker_sync: dispatched to {worker_id}, tasks={len(dispatch.get('tasks', []))}")
            return result
    except Exception as e:
        logger.warning(f"Failed to push dispatch to worker {worker_id}: {e}")
        return False
