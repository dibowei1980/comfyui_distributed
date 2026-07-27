import base64
import csv
import hashlib
import importlib
import io
import json
import logging
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse

import urllib.request
import uuid
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePath
from typing import Any, Protocol

from shared.config import get_settings
from shared.logging import init_logging
from shared.logging.context import bind_task_id, bind_worker_id
from shared.storage.factory import build_storage_gateway
from shared.timezone import UTC8, isoformat_utc8, now_utc8
from worker.app.runtime.cache_evictor import CacheEvictor
from worker.app.runtime.download_lock import create_download_lock
from worker.app.runtime.model_hash_index import ModelHashIndex
from worker.app.runtime.model_usage_guard import ModelUsageGuard
from worker.app.runtime.preheat_executor import pull_preheat_plans, report_preheat_result
from worker.app.runtime.storage_verify import verify_input_storage_shared, verify_model_storage_shared

logger = logging.getLogger("worker.runtime")
_gpu_collection_logged_events: set[str] = set()


class _ComfyWebSocketClient:
    def __init__(self, *, base_url: str, client_id: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self._ws = None
        self._thread = None
        self._ping_thread = None
        self._stop_event = threading.Event()
        self._task_events: dict[str, threading.Event] = {}
        self._task_status: dict[str, dict] = {}
        self._queue_info: dict = {}
        self._lock = threading.Lock()
        self._connected = False
        self._logger = logging.getLogger("worker.ws")

    def start(self) -> None:
        try:
            import websocket
        except ImportError:
            self._logger.warning("websocket-client not installed, falling back to polling")
            return

        ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url}/ws?clientId={self.client_id}"

        self._thread = threading.Thread(target=self._run_ws, args=(ws_url,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2)
        if self._ping_thread:
            self._ping_thread.join(timeout=2)

    def _run_ws(self, ws_url: str) -> None:
        try:
            import websocket
        except ImportError:
            return

        while not self._stop_event.is_set():
            try:
                self._ws = websocket.create_connection(ws_url, timeout=30)
                self._ws.settimeout(60)
                self._connected = True
                self._logger.info(f"WebSocket connected: {self.client_id}")

                def ping_loop():
                    while not self._stop_event.is_set() and self._connected:
                        try:
                            time.sleep(25)
                            if self._ws and self._connected:
                                self._ws.ping()
                        except Exception:
                            break

                self._ping_thread = threading.Thread(target=ping_loop, daemon=True)
                self._ping_thread.start()

                while not self._stop_event.is_set():
                    try:
                        result = self._ws.recv()
                        if result is None:
                            break
                        self._handle_message(result)
                    except websocket.WebSocketTimeoutException:
                        continue
                    except Exception as e:
                        if self._stop_event.is_set():
                            break
                        self._logger.warning(f"WebSocket recv error: {e}")
                        break

            except Exception as e:
                self._logger.warning(f"WebSocket connection error: {e}")

            finally:
                self._connected = False
                if self._ws:
                    try:
                        self._ws.close()
                    except Exception:
                        pass

            if not self._stop_event.is_set():
                time.sleep(2)

    def _handle_message(self, data: str) -> None:
        try:
            msg = json.loads(data)
            msg_type = msg.get("type")
            msg_data = msg.get("data", {})

            if msg_type == "status":
                status_info = msg_data.get("status", {})
                with self._lock:
                    self._queue_info = status_info

            elif msg_type == "executing":
                prompt_id = msg_data.get("prompt_id")
                node = msg_data.get("node")
                if prompt_id and node is None:
                    with self._lock:
                        entry = self._task_status.get(prompt_id, {})
                        entry["status"] = "executing_done"
                        self._task_status[prompt_id] = entry
                        if prompt_id in self._task_events:
                            self._task_events[prompt_id].set()

            elif msg_type == "webapp_task_done":
                prompt_id = msg_data.get("taskId")
                task_status = msg_data.get("status")
                if prompt_id:
                    with self._lock:
                        entry = self._task_status.get(prompt_id, {})
                        entry["status"] = task_status or "completed"
                        task_obj = msg_data.get("task") or {}
                        output_files = task_obj.get("outputFiles") or []
                        if output_files:
                            entry["outputFiles"] = output_files
                        self._task_status[prompt_id] = entry
                        if prompt_id in self._task_events:
                            self._task_events[prompt_id].set()

            elif msg_type == "progress_state":
                prompt_id = msg_data.get("prompt_id")
                if prompt_id:
                    with self._lock:
                        if prompt_id not in self._task_status:
                            self._task_status[prompt_id] = {"status": "running"}
                        nodes = msg_data.get("nodes", {})
                        if nodes:
                            total = len(nodes)
                            finished = sum(1 for n in nodes.values() if n.get("state") == "finished")
                            if total > 0:
                                self._task_status[prompt_id]["progress"] = finished / total

            elif msg_type == "execution_error":
                prompt_id = msg_data.get("prompt_id")
                if prompt_id:
                    error_entry = {
                        "node_id": msg_data.get("node_id"),
                        "node_type": msg_data.get("node_type"),
                        "exception_message": msg_data.get("exception_message"),
                        "exception_type": msg_data.get("exception_type"),
                        "traceback": msg_data.get("traceback"),
                    }
                    with self._lock:
                        entry = self._task_status.get(prompt_id, {})
                        node_errors = entry.get("node_errors")
                        if not isinstance(node_errors, dict):
                            node_errors = {}
                        node_key = str(error_entry.get("node_id") or "_errors")
                        existing = node_errors.get(node_key)
                        if isinstance(existing, list):
                            existing.append(error_entry)
                        elif existing:
                            node_errors[node_key] = [existing, error_entry]
                        else:
                            node_errors[node_key] = [error_entry]
                        entry["node_errors"] = node_errors
                        self._task_status[prompt_id] = entry
                    self._logger.warning(
                        f"execution_error: prompt_id={prompt_id} node={error_entry['node_id']} "
                        f"type={error_entry['node_type']} msg={error_entry['exception_message']}"
                    )

        except Exception as e:
            self._logger.warning(f"WebSocket message parse error: {e}")

    def register_task(self, prompt_id: str) -> threading.Event:
        event = threading.Event()
        with self._lock:
            self._task_events[prompt_id] = event
            if prompt_id in self._task_status:
                del self._task_status[prompt_id]
        return event

    def unregister_task(self, prompt_id: str) -> None:
        with self._lock:
            self._task_events.pop(prompt_id, None)
            self._task_status.pop(prompt_id, None)

    def get_task_status(self, prompt_id: str) -> dict | None:
        with self._lock:
            return self._task_status.get(prompt_id)

    def get_queue_info(self) -> dict:
        with self._lock:
            return dict(self._queue_info)

    def is_connected(self) -> bool:
        return self._connected


class _MasterWebSocketClient:
    def __init__(self, *, base_url: str, worker_id: str, token: str, dispatch_callback: Any, recover_callback: Any = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.worker_id = worker_id
        self.token = token
        self.dispatch_callback = dispatch_callback
        self.recover_callback = recover_callback
        self._ws = None
        self._thread = None
        self._stop_event = threading.Event()
        self._connected = False
        self._logger = logging.getLogger("worker.master_ws")

    def start(self) -> None:
        try:
            import websocket
        except ImportError:
            self._logger.warning("websocket-client not installed, falling back to polling")
            return

        ws_url = self.base_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = f"{ws_url}/internal/v1/worker/ws?worker_id={self.worker_id}&token={self.token}"

        self._thread = threading.Thread(target=self._run_ws, args=(ws_url,), daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
        if self._thread:
            self._thread.join(timeout=2)

    def _run_ws(self, ws_url: str) -> None:
        try:
            import websocket
        except ImportError:
            return

        while not self._stop_event.is_set():
            try:
                self._ws = websocket.create_connection(ws_url, timeout=30)
                self._ws.settimeout(60)
                self._connected = True
                self._logger.info(f"Master WebSocket connected: {self.worker_id}")

                def ping_loop():
                    while not self._stop_event.is_set() and self._connected:
                        try:
                            time.sleep(25)
                            if self._ws and self._connected:
                                self._ws.send("ping")
                        except Exception:
                            break

                ping_thread = threading.Thread(target=ping_loop, daemon=True)
                ping_thread.start()

                while not self._stop_event.is_set():
                    try:
                        result = self._ws.recv()
                        if result is None:
                            break
                        if result == "pong":
                            continue
                        self._handle_message(result)
                    except websocket.WebSocketTimeoutException:
                        continue
                    except Exception as e:
                        if self._stop_event.is_set():
                            break
                        self._logger.warning(f"Master WebSocket recv error: {e}")
                        break

            except Exception as e:
                self._logger.warning(f"Master WebSocket connection error: {e}")

            finally:
                self._connected = False
                if self._ws:
                    try:
                        self._ws.close()
                    except Exception:
                        pass

            if not self._stop_event.is_set():
                time.sleep(2)

    def _handle_message(self, data: str) -> None:
        try:
            msg = json.loads(data)
            msg_type = msg.get("type")
            msg_data = msg.get("data", {})

            if msg_type == "dispatch":
                self._logger.info(f"Received dispatch via WebSocket")
                if self.dispatch_callback:
                    self.dispatch_callback(msg_data)
            elif msg_type == "recover":
                self._logger.info(f"Received recover via WebSocket")
                if self.recover_callback:
                    self.recover_callback(msg_data)

        except Exception as e:
            self._logger.warning(f"Master WebSocket message parse error: {e}")

    def send_state_report(self, state: dict) -> bool:
        if not self._connected or not self._ws:
            return False
        try:
            msg = json.dumps({"type": "state_report", "data": state}, ensure_ascii=False)
            self._ws.send(msg)
            return True
        except Exception as e:
            self._logger.warning(f"Failed to send state report: {e}")
            return False

    def is_connected(self) -> bool:
        return self._connected


@dataclass(frozen=True)
class _HttpResponse:
    status: int
    data: dict | None
    raw: bytes


@dataclass(frozen=True)
class _ExecutionFailure(Exception):
    error_code: str
    error_message: str
    node_errors: dict | None = None

    def __str__(self) -> str:
        return f"{self.error_code}:{self.error_message}"


@dataclass(frozen=True)
class _MasterClientError(Exception):
    action: str
    status: int
    error_code: str
    error_message: str
    raw: bytes

    def __str__(self) -> str:
        raw_preview = self.raw[:200] if self.raw else b""
        return (
            f"{self.action}_failed:{self.status}:{self.error_code}:{self.error_message}:{raw_preview!r}"
        )


@dataclass
class _ModelCacheEntry:
    model_key: str
    path: Path
    size_bytes: int
    last_access_ts: float
    expire_at_ts: float
    status: str


class _WorkerRuntimeStateStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path.as_posix())
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worker_webapp_binding (
                        webapp_id TEXT PRIMARY KEY,
                        runtime_webapp_id TEXT NOT NULL,
                        workflow_hash TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                # 兼容已有数据库：补充 workflow_hash 列
                try:
                    conn.execute(
                        "ALTER TABLE worker_webapp_binding ADD COLUMN workflow_hash TEXT NOT NULL DEFAULT ''"
                    )
                except sqlite3.OperationalError:
                    pass
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worker_model_cache_index (
                        model_key TEXT PRIMARY KEY,
                        relative_path TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        last_access_ts REAL NOT NULL,
                        expire_at_ts REAL NOT NULL,
                        status TEXT NOT NULL
                    )
                    """
                )
                conn.commit()

    def load_webapp_bindings(self) -> dict[str, tuple[str, str]]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT webapp_id, runtime_webapp_id, workflow_hash
                    FROM worker_webapp_binding
                    """
                ).fetchall()
        result: dict[str, tuple[str, str]] = {}
        for row in rows:
            webapp_id = str(row["webapp_id"] or "").strip()
            runtime_webapp_id = str(row["runtime_webapp_id"] or "").strip()
            workflow_hash = str(row["workflow_hash"] or "").strip()
            if webapp_id and runtime_webapp_id:
                result[webapp_id] = (runtime_webapp_id, workflow_hash)
        return result

    def upsert_webapp_binding(self, webapp_id: str, runtime_webapp_id: str, workflow_hash: str) -> None:
        now_iso = isoformat_utc8(now_utc8())
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO worker_webapp_binding(webapp_id, runtime_webapp_id, workflow_hash, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(webapp_id)
                    DO UPDATE SET runtime_webapp_id=excluded.runtime_webapp_id, workflow_hash=excluded.workflow_hash, updated_at=excluded.updated_at
                    """,
                    (webapp_id, runtime_webapp_id, workflow_hash, now_iso),
                )
                conn.commit()

    def load_cache_entries(self) -> list[dict]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT model_key, relative_path, size_bytes, last_access_ts, expire_at_ts, status
                    FROM worker_model_cache_index
                    """
                ).fetchall()
        result: list[dict] = []
        for row in rows:
            result.append(
                {
                    "model_key": str(row["model_key"] or "").strip(),
                    "relative_path": str(row["relative_path"] or "").strip(),
                    "size_bytes": int(row["size_bytes"] or 0),
                    "last_access_ts": float(row["last_access_ts"] or 0.0),
                    "expire_at_ts": float(row["expire_at_ts"] or 0.0),
                    "status": str(row["status"] or "ready"),
                }
            )
        return result

    def upsert_cache_entry(self, entry: _ModelCacheEntry, relative_path: str) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO worker_model_cache_index(
                        model_key, relative_path, size_bytes, last_access_ts, expire_at_ts, status
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(model_key)
                    DO UPDATE SET
                        relative_path=excluded.relative_path,
                        size_bytes=excluded.size_bytes,
                        last_access_ts=excluded.last_access_ts,
                        expire_at_ts=excluded.expire_at_ts,
                        status=excluded.status
                    """,
                    (
                        entry.model_key,
                        relative_path,
                        int(entry.size_bytes),
                        float(entry.last_access_ts),
                        float(entry.expire_at_ts),
                        entry.status,
                    ),
                )
                conn.commit()

    def delete_cache_entry(self, model_key: str) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute("DELETE FROM worker_model_cache_index WHERE model_key = ?", (model_key,))
                conn.commit()


def _compute_workflow_hash(workflow_json: dict) -> str:
    """计算 workflow_json 的稳定哈希，用于 webapp 绑定缓存失效判断。"""
    payload = json.dumps(workflow_json, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class _WebappBindingStore:
    def __init__(self, state_store: _WorkerRuntimeStateStore) -> None:
        self._lock = threading.Lock()
        self._state_store = state_store
        self._items: dict[str, tuple[str, str]] = self._state_store.load_webapp_bindings()

    def get(self, webapp_id: str) -> tuple[str, str] | None:
        key = str(webapp_id).strip()
        if not key:
            return None
        with self._lock:
            value = self._items.get(key)
            return value if value else None

    def bind(self, webapp_id: str, runtime_webapp_id: str, workflow_hash: str) -> None:
        key = str(webapp_id).strip()
        value = str(runtime_webapp_id).strip()
        if not key or not value:
            return
        with self._lock:
            self._items[key] = (value, workflow_hash)
        self._state_store.upsert_webapp_binding(key, value, workflow_hash)


def _join_url(base: str, path: str) -> str:
    return base.rstrip("/") + "/" + path.lstrip("/")


def _http_request_json(
    *,
    method: str,
    url: str,
    payload: dict | None,
    headers: dict[str, str] | None,
    timeout_sec: int,
) -> _HttpResponse:
    body: bytes | None
    if payload is None:
        body = None
    else:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url=url, method=method, data=body)
    req.add_header("Content-Type", "application/json")
    if headers:
        for k, v in headers.items():
            if v:
                req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else None
            except Exception:
                data = None
            return _HttpResponse(status=int(getattr(resp, "status", 200)), data=data, raw=raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            data = None
        return _HttpResponse(status=int(getattr(exc, "code", 500)), data=data, raw=raw)


def _http_request_bytes(*, url: str, timeout_sec: int) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout_sec) as resp:
        return resp.read()


def _http_upload_file(*, url: str, filename: str, data: bytes, headers: dict[str, str] | None, timeout_sec: int) -> _HttpResponse:
    boundary = f"----WebKitFormBoundary{uuid.uuid4().hex[:16]}"
    body = bytearray()
    body.extend(f"--{boundary}\r\n".encode("utf-8"))
    body.extend(f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode("utf-8"))
    body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
    body.extend(data)
    body.extend(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    req = urllib.request.Request(url=url, method="POST", data=bytes(body))
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    if headers:
        for k, v in headers.items():
            if v:
                req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else None
            except Exception:
                data = None
            return _HttpResponse(status=int(getattr(resp, "status", 200)), data=data, raw=raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw else None
        except Exception:
            data = None
        return _HttpResponse(status=int(getattr(exc, "code", 500)), data=data, raw=raw)


def _response_error_code(resp: _HttpResponse) -> str:
    if not isinstance(resp.data, dict):
        return ""
    return str(resp.data.get("code") or "").strip()


def _response_error_message(resp: _HttpResponse) -> str:
    if not isinstance(resp.data, dict):
        return ""
    return str(resp.data.get("message") or "").strip()


def _parse_validation_node_errors(text: str) -> dict | None:
    errors: dict = {}
    current_node_id: str | None = None
    current_error: dict | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = re.match(r"\*\s+([^\s]+)\s+(\d+):", line)
        if match:
            node_type, node_id = match.groups()
            current_node_id = node_id
            current_error = {"node_id": node_id, "node_type": node_type, "errors": []}
            errors.setdefault(node_id, []).append(current_error)
            continue
        if current_error is not None and line.startswith("-"):
            current_error["errors"].append(line.lstrip("- ").strip())
    return errors if errors else None


def _response_node_errors(resp: _HttpResponse) -> dict | None:
    if not isinstance(resp.data, dict):
        return _parse_validation_node_errors(resp.raw.decode("utf-8", errors="ignore")) if resp.raw else None
    candidates = [resp.data.get("node_errors"), resp.data.get("nodeErrors")]
    data = resp.data.get("data")
    if isinstance(data, dict):
        candidates.extend([data.get("node_errors"), data.get("nodeErrors")])
    for item in candidates:
        if isinstance(item, dict):
            return item
        if isinstance(item, list):
            errors = [x for x in item if isinstance(x, dict)]
            return {"_errors": errors} if errors else None
    text = "\n".join(str(resp.data.get(key) or "") for key in ("message", "error", "failedReason"))
    parsed = _parse_validation_node_errors(text)
    if parsed:
        return parsed
    return _parse_validation_node_errors(resp.raw.decode("utf-8", errors="ignore")) if resp.raw else None


def _raise_master_client_error(action: str, resp: _HttpResponse) -> None:
    raise _MasterClientError(
        action=action,
        status=int(resp.status),
        error_code=_response_error_code(resp),
        error_message=_response_error_message(resp),
        raw=resp.raw[:200],
    )


def _should_reregister_worker(exc: Exception) -> bool:
    return isinstance(exc, _MasterClientError) and int(exc.status) == 404 and exc.error_code == "WORKER_NOT_FOUND"


def _is_connection_error(exc: Exception) -> bool:
    if isinstance(exc, (urllib.error.URLError, ConnectionRefusedError, OSError)):
        return True
    if isinstance(exc, _MasterClientError) and exc.status >= 500:
        return True
    return False


def _call_with_worker_reregister(action, register_worker):
    try:
        return action()
    except Exception as exc:
        if _is_connection_error(exc):
            logger.warning(f"Master unreachable during action, will retry next cycle: {exc}")
            return None
        if not _should_reregister_worker(exc):
            raise
        try:
            register_worker()
        except Exception as reg_exc:
            if _is_connection_error(reg_exc):
                logger.warning(f"Master unreachable during re-register, will retry next cycle: {reg_exc}")
                return None
            raise
        return action()


def _guess_ip() -> str:
    try:
        hostname = socket.gethostname()
        ip = socket.gethostbyname(hostname)
        if ip and ip != "127.0.0.1":
            return ip
    except Exception:
        pass
    return "127.0.0.1"


def _is_retryable_io_error(exc: Exception) -> bool:
    return isinstance(exc, (TimeoutError, urllib.error.URLError, OSError))


def _log_gpu_collection_once(level: str, event: str, **extra) -> None:
    if event in _gpu_collection_logged_events:
        return
    _gpu_collection_logged_events.add(event)
    payload = {"event": event}
    payload.update(extra)
    getattr(logger, level)(event, extra=payload)


def _parse_gpu_metric_int(value, default: int = 0) -> int:
    text = str(value or "").strip()
    if not text or text.upper() == "N/A":
        return default
    try:
        return int(float(text))
    except Exception:
        return default


def _parse_gpu_temperature(value) -> int | None:
    text = str(value or "").strip()
    if not text or text.upper() == "N/A":
        return None
    try:
        return int(float(text))
    except Exception:
        return None


def _run_nvidia_smi_query(executable: str, args: list[str], timeout: int = 10) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=timeout,
            check=False,
        )
    except Exception as exc:
        _log_gpu_collection_once(
            "warning",
            "gpu_collection_nvidia_smi_exec_failed",
            error=str(exc)[:200],
        )
        return None


def _lookup_process_name(pid: int) -> str | None:
    if pid <= 0:
        return None
    try:
        if shutil.which("tasklist"):
            completed = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=5,
                check=False,
            )
            if int(completed.returncode or 0) == 0:
                rows = list(csv.reader(line for line in (completed.stdout or "").splitlines() if line.strip()))
                if rows and rows[0]:
                    return str(rows[0][0] or "").strip() or None
        completed = subprocess.run(
            ["ps", "-p", str(pid), "-o", "comm="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="ignore",
            timeout=5,
            check=False,
        )
        if int(completed.returncode or 0) == 0:
            return (completed.stdout or "").strip() or None
    except Exception:
        return None
    return None


def _normalize_gpu_processes(processes: list[dict]) -> list[dict]:
    merged: dict[tuple[int, str], dict] = {}
    for item in processes:
        pid = _parse_gpu_metric_int(item.get("pid"), default=0)
        kind = str(item.get("type") or "unknown").strip() or "unknown"
        if pid <= 0:
            continue
        key = (pid, kind)
        merged[key] = {
            "pid": pid,
            "process_name": str(item.get("process_name") or "").strip() or None,
            "used_memory_mb": _parse_gpu_metric_int(item.get("used_memory_mb"), default=0),
            "type": kind,
        }
    return sorted(merged.values(), key=lambda entry: (entry["pid"], entry["type"]))


def _collect_gpu_processes_from_nvidia_smi(executable: str) -> dict[str, list[dict]]:
    completed = _run_nvidia_smi_query(
        executable,
        [
            "--query-compute-apps=gpu_uuid,pid,process_name,used_memory",
            "--format=csv,noheader,nounits",
        ],
    )
    if completed is None or int(completed.returncode or 0) != 0:
        return {}
    process_map: dict[str, list[dict]] = {}
    reader = csv.reader(line for line in (completed.stdout or "").splitlines() if line.strip())
    for raw_row in reader:
        if len(raw_row) < 4:
            continue
        gpu_uuid = str(raw_row[0] or "").strip()
        if not gpu_uuid:
            continue
        process_map.setdefault(gpu_uuid, []).append(
            {
                "pid": _parse_gpu_metric_int(raw_row[1]),
                "process_name": str(raw_row[2] or "").strip() or None,
                "used_memory_mb": _parse_gpu_metric_int(raw_row[3]),
                "type": "compute",
            }
        )
    return process_map


def _collect_gpus_from_nvidia_smi() -> list[dict]:
    executable = shutil.which("nvidia-smi")
    if not executable:
        _log_gpu_collection_once("warning", "gpu_collection_nvidia_smi_missing")
        return []
    completed = _run_nvidia_smi_query(
        executable,
        [
            "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu,multiprocessor_count",
            "--format=csv,noheader,nounits",
        ],
    )
    if completed is None:
        return []
    if int(completed.returncode or 0) != 0:
        completed = _run_nvidia_smi_query(
            executable,
            [
                "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
        )
    if completed is None:
        return []
    if int(completed.returncode or 0) != 0:
        _log_gpu_collection_once(
            "warning",
            "gpu_collection_nvidia_smi_failed",
            returncode=int(completed.returncode or 0),
            stderr=(completed.stderr or "")[:200],
        )
        return []
    process_map = _collect_gpu_processes_from_nvidia_smi(executable)
    rows: list[dict] = []
    reader = csv.reader(line for line in (completed.stdout or "").splitlines() if line.strip())
    for raw_row in reader:
        if len(raw_row) < 7:
            continue
        gpu_uuid = str(raw_row[1] or "").strip()
        processes = _normalize_gpu_processes(process_map.get(gpu_uuid, []))
        rows.append(
            {
                "gpu_index": _parse_gpu_metric_int(raw_row[0]),
                "gpu_name": str(raw_row[2] or "").strip(),
                "gpu_core_count": _parse_gpu_metric_int(raw_row[7]) if len(raw_row) >= 8 else None,
                "total_memory_mb": _parse_gpu_metric_int(raw_row[3]),
                "used_memory_mb": _parse_gpu_metric_int(raw_row[4]),
                "utilization_percent": _parse_gpu_metric_int(raw_row[5]),
                "temperature_c": _parse_gpu_temperature(raw_row[6]),
                "process_count": len(processes),
                "processes": processes,
            }
        )
    if rows:
        _log_gpu_collection_once("info", "gpu_collection_fallback_nvidia_smi", gpu_count=len(rows))
    return rows


def _load_pynvml():
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="The pynvml package is deprecated\\. Please install nvidia-ml-py instead\\..*",
            category=FutureWarning,
        )
        return importlib.import_module("pynvml")


def _collect_gpus() -> list[dict]:
    try:
        pynvml = _load_pynvml()
    except Exception as exc:
        _log_gpu_collection_once("warning", "gpu_collection_pynvml_unavailable", error=str(exc)[:200])
        return _collect_gpus_from_nvidia_smi()
    rows: list[dict] = []
    try:
        pynvml.nvmlInit()
        count = int(pynvml.nvmlDeviceGetCount())
        for idx in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(idx)
            name_raw = pynvml.nvmlDeviceGetName(handle)
            if isinstance(name_raw, bytes):
                gpu_name = name_raw.decode("utf-8", errors="ignore")
            else:
                gpu_name = str(name_raw)
            memory_info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            util_info = pynvml.nvmlDeviceGetUtilizationRates(handle)
            temperature_c: int | None
            try:
                temperature_c = int(pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU))
            except Exception:
                temperature_c = None
            gpu_core_count: int | None
            try:
                attributes = pynvml.nvmlDeviceGetAttributes_v2(handle)
                gpu_core_count = int(getattr(attributes, "multiprocessorCount", 0) or 0)
            except Exception:
                gpu_core_count = None
            processes: list[dict] = []
            try:
                compute_processes = list(pynvml.nvmlDeviceGetComputeRunningProcesses(handle) or [])
            except Exception:
                compute_processes = []
            try:
                graphics_processes = list(pynvml.nvmlDeviceGetGraphicsRunningProcesses(handle) or [])
            except Exception:
                graphics_processes = []
            for process in compute_processes:
                pid = int(getattr(process, "pid", 0) or 0)
                processes.append(
                    {
                        "pid": pid,
                        "process_name": _lookup_process_name(pid),
                        "used_memory_mb": int(int(getattr(process, "usedGpuMemory", 0) or 0) / (1024 * 1024)),
                        "type": "compute",
                    }
                )
            for process in graphics_processes:
                pid = int(getattr(process, "pid", 0) or 0)
                processes.append(
                    {
                        "pid": pid,
                        "process_name": _lookup_process_name(pid),
                        "used_memory_mb": int(int(getattr(process, "usedGpuMemory", 0) or 0) / (1024 * 1024)),
                        "type": "graphics",
                    }
                )
            processes = _normalize_gpu_processes(processes)
            rows.append(
                {
                    "gpu_index": int(idx),
                    "gpu_name": gpu_name,
                    "gpu_core_count": gpu_core_count,
                    "total_memory_mb": int(int(memory_info.total) / (1024 * 1024)),
                    "used_memory_mb": int(int(memory_info.used) / (1024 * 1024)),
                    "utilization_percent": int(getattr(util_info, "gpu", 0) or 0),
                    "temperature_c": temperature_c,
                    "process_count": len(processes),
                    "processes": processes,
                }
            )
    except Exception as exc:
        _log_gpu_collection_once("warning", "gpu_collection_pynvml_failed", error=str(exc)[:200])
        return _collect_gpus_from_nvidia_smi()
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass
    return rows


class _ModelCacheRuntime:
    def __init__(
        self,
        state_store: _WorkerRuntimeStateStore,
        hash_index: ModelHashIndex | None = None,
        comfy_client: "_ComfyWebAppClient | None" = None,
        master_client: "_MasterClient | None" = None,
        model_delivery_mode: str = "local",
        db_dsn: str = "",
    ) -> None:
        self.settings = get_settings()
        self._hash_index = hash_index
        self._comfy_client = comfy_client
        self._master_client = master_client
        self._master_signature: dict | None = None
        self._shared_storage_detected: bool | None = None
        self._model_delivery_mode = model_delivery_mode
        self._db_dsn = db_dsn
        self.cache_root = self._resolve_cache_root()
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, _ModelCacheEntry] = {}
        self._lock = threading.Lock()
        self._model_locks: dict[str, threading.Lock] = {}
        self._usage_guard = ModelUsageGuard()
        self._evictor = CacheEvictor(self._usage_guard, candidate_provider=self._candidate_keys)
        self._state_store = state_store
        self._last_cold_cleanup_ts = 0.0
        self._load_persisted_index()
    
    def set_model_delivery_mode(self, mode: str) -> None:
        self._model_delivery_mode = mode

    def set_master_signature(self, signature: dict | None) -> None:
        self._master_signature = signature if isinstance(signature, dict) else None
        self._shared_storage_detected = None

    def _read_local_lock(self) -> dict | None:
        if self._comfy_client is None:
            return None
        try:
            local_models_path = self._comfy_client.get_models_path()
        except Exception as e:
            logger.warning(f"Failed to get local models path: {e}")
            return None
        if not local_models_path:
            return None
        lock_file = Path(local_models_path) / ".master_model_lock.json"
        if not lock_file.exists():
            return None
        try:
            with open(lock_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Failed to read local lock file: {e}")
            return None

    def _check_shared_storage(self) -> bool:
        if self._shared_storage_detected is not None:
            return self._shared_storage_detected
        master_sig = self._master_signature or {}
        local_sig = self._read_local_lock() or {}
        matched = bool(
            master_sig.get("signature")
            and master_sig.get("signature") == local_sig.get("signature")
            and master_sig.get("master_id") == local_sig.get("master_id")
        )
        self._shared_storage_detected = matched
        return matched

    def needs_cache(self) -> bool:
        return not self._check_shared_storage()

    def _resolve_cache_root(self) -> Path:
        model_root = self.settings.worker.MODEL_CACHE_ROOT.strip()
        if model_root:
            return Path(model_root)
        return Path.cwd().joinpath(".worker_storage").joinpath("model_cache")

    @property
    def root(self) -> Path:
        return self.cache_root

    def _candidate_keys(self) -> list[str]:
        now = time.time()
        rows = sorted(
            self._entries.values(),
            key=lambda item: (
                item.expire_at_ts > now,
                item.last_access_ts,
                item.size_bytes,
            ),
        )
        return [item.model_key for item in rows]

    def _sanitize_model_key(self, model_key: str) -> str:
        sanitized = model_key.replace("\\", "/").strip().lstrip("/")
        sanitized = sanitized.replace("../", "").replace("..\\", "")
        return sanitized.replace(":", "__")

    def _cache_path(self, model_key: str) -> Path:
        return self.root.joinpath(self._sanitize_model_key(model_key))

    def _relative_cache_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except Exception:
            return self._sanitize_model_key(path.name)

    def _abs_cache_path_from_relative(self, relative_path: str) -> Path:
        safe_relative = PurePath(str(relative_path).replace("\\", "/"))
        parts = [part for part in safe_relative.parts if part not in {"", ".", ".."}]
        return self.root.joinpath(*parts)

    def _expected_sha256(self, model_key: str) -> str | None:
        if ":" not in model_key:
            return None
        value = model_key.rsplit(":", 1)[1].strip().lower()
        return value or None

    def _sha256_file(self, path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as rf:
            while True:
                chunk = rf.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    def _is_valid(self, path: Path, expected_sha256: str | None) -> bool:
        if not path.exists() or not path.is_file():
            return False
        if expected_sha256 is None:
            return True
        return self._sha256_file(path) == expected_sha256

    def _download_to_cache(self, model_key: str) -> Path:
        source_root = str(self.settings.worker.MODEL_CACHE_SOURCE_ROOT or "").strip()
        if not source_root:
            raise _ExecutionFailure("MODEL_CACHE_SOURCE_ROOT_NOT_CONFIGURED", model_key)
        
        relative_path = self._sanitize_model_key(model_key)
        source_path = Path(source_root) / relative_path
        if not source_path.exists():
            raise _ExecutionFailure("MODEL_SOURCE_NOT_FOUND", f"{model_key}: {source_path}")
        
        target = self._cache_path(model_key)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.with_suffix(target.suffix + ".tmp")
        
        try:
            import shutil
            shutil.copy2(source_path, tmp_path)
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise _ExecutionFailure("MODEL_CACHE_COPY_FAILED", str(exc)) from exc
        
        expected = self._expected_sha256(model_key)
        if expected and self._sha256_file(tmp_path) != expected:
            tmp_path.unlink(missing_ok=True)
            raise _ExecutionFailure("MODEL_HASH_MISMATCH", model_key)
        tmp_path.replace(target)
        return target

    def _get_model_lock(self, model_key: str) -> threading.Lock:
        with self._lock:
            lock = self._model_locks.get(model_key)
            if lock is None:
                lock = threading.Lock()
                self._model_locks[model_key] = lock
            return lock

    def _touch_usage_state(self, model_key: str) -> None:
        state = self._usage_guard._states.get(model_key)
        if state is not None:
            return
        self._usage_guard.acquire_ref(model_key=model_key, task_id="bootstrap", lease_sec=60)
        self._usage_guard.release_ref(model_key=model_key, task_id="bootstrap")

    def _save_entry(self, entry: _ModelCacheEntry) -> None:
        self._entries[entry.model_key] = entry
        self._touch_usage_state(entry.model_key)
        self._state_store.upsert_cache_entry(entry, self._relative_cache_path(entry.path))

    def _remove_entry(self, model_key: str) -> None:
        self._entries.pop(model_key, None)
        self._usage_guard._states.pop(model_key, None)
        self._state_store.delete_cache_entry(model_key)

    def _load_persisted_index(self) -> None:
        now = time.time()
        loaded = self._state_store.load_cache_entries()
        for item in loaded:
            model_key = str(item.get("model_key", "")).strip()
            relative_path = str(item.get("relative_path", "")).strip()
            if not model_key or not relative_path:
                continue
            cache_path = self._abs_cache_path_from_relative(relative_path)
            expected = self._expected_sha256(model_key)
            if not self._is_valid(cache_path, expected):
                self._state_store.delete_cache_entry(model_key)
                continue
            stat = cache_path.stat()
            entry = _ModelCacheEntry(
                model_key=model_key,
                path=cache_path,
                size_bytes=int(stat.st_size),
                last_access_ts=max(float(item.get("last_access_ts", now) or now), 0.0),
                expire_at_ts=max(float(item.get("expire_at_ts", now) or now), 0.0),
                status=str(item.get("status", "ready") or "ready"),
            )
            self._entries[model_key] = entry
            self._touch_usage_state(model_key)

    def _parse_required_models(self, workflow_json: dict, webapp_node_info: list[dict] | None = None) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()

        def add_model(value: object) -> None:
            text_value = str(value).strip()
            if not text_value:
                return
            if text_value in seen:
                return
            seen.add(text_value)
            result.append(text_value)

        raw = workflow_json.get("required_models")
        if isinstance(raw, list):
            for item in raw:
                add_model(item)
        if result:
            return result
        keywords = ("model", "ckpt", "checkpoint", "lora", "vae", "clip", "unet")
        for item in webapp_node_info or []:
            if not isinstance(item, dict):
                continue
            field_name = str(item.get("fieldName", "")).lower()
            field_type = str(item.get("fieldType", "")).upper()
            if field_type in {"MODEL", "CHECKPOINT", "LORA", "VAE", "CLIP", "UNET"} or any(
                key in field_name for key in keywords
            ):
                add_model(item.get("fieldValue"))
        nodes = workflow_json.get("nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                for key, value in node.items():
                    if not isinstance(key, str):
                        continue
                    key_lower = key.lower()
                    if not any(k in key_lower for k in keywords):
                        continue
                    if isinstance(value, str):
                        add_model(value)
                    elif isinstance(value, dict):
                        for nested_key, nested_value in value.items():
                            if isinstance(nested_key, str) and any(k in nested_key.lower() for k in keywords):
                                if isinstance(nested_value, (str, int, float)):
                                    add_model(nested_value)
                    elif isinstance(value, list):
                        for nested in value:
                            if isinstance(nested, (str, int, float)):
                                add_model(nested)
                inputs = node.get("inputs")
                if isinstance(inputs, dict):
                    for input_key, input_value in inputs.items():
                        if not isinstance(input_key, str):
                            continue
                        if not any(k in input_key.lower() for k in keywords):
                            continue
                        if isinstance(input_value, (str, int, float)):
                            add_model(input_value)
        return result

    def prepare_for_task(
        self,
        task_id: str,
        workflow_json: dict,
        webapp_node_info: list[dict] | None = None,
    ) -> list[str]:
        required = self._parse_required_models(workflow_json, webapp_node_info=webapp_node_info)
        if not required:
            return []
        acquired: list[str] = []
        ttl_sec = int(self.settings.worker.MODEL_CACHE_DEFAULT_TTL_SEC)
        retries = int(self.settings.worker.MODEL_DOWNLOAD_MAX_RETRY)
        lock_ttl_sec = int(self.settings.storage.DOWNLOAD_LOCK_TTL_SEC)
        with self._lock:
            self._usage_guard.recover_leases()
        for model_key in required:
            with self._lock:
                self._usage_guard.acquire_ref(model_key=model_key, task_id=task_id, lease_sec=ttl_sec)
            acquired.append(model_key)
            
            download_lock = create_download_lock(
                model_key=model_key,
                model_delivery_mode=self._model_delivery_mode,
                cache_root=self.cache_root,
                db_dsn=self._db_dsn,
                ttl_sec=lock_ttl_sec,
            )
            
            with download_lock:
                now = time.time()
                cache_path = self._cache_path(model_key)
                expected = self._expected_sha256(model_key)
                if self._is_valid(cache_path, expected):
                    stat = cache_path.stat()
                    with self._lock:
                        self._save_entry(
                            _ModelCacheEntry(
                                model_key=model_key,
                                path=cache_path,
                                size_bytes=int(stat.st_size),
                                last_access_ts=now,
                                expire_at_ts=now + ttl_sec,
                                status="ready",
                            )
                        )
                    continue
                ok = False
                for attempt in range(retries + 1):
                    try:
                        cached = self._download_to_cache(model_key)
                        stat = cached.stat()
                        now = time.time()
                        with self._lock:
                            self._save_entry(
                                _ModelCacheEntry(
                                    model_key=model_key,
                                    path=cached,
                                    size_bytes=int(stat.st_size),
                                    last_access_ts=now,
                                    expire_at_ts=now + ttl_sec,
                                    status="ready",
                                )
                            )
                        ok = True
                        break
                    except _ExecutionFailure:
                        raise
                    except Exception as exc:
                        if attempt >= retries:
                            raise _ExecutionFailure("MODEL_CACHE_MISS_DOWNLOAD_FAILED", str(exc)) from exc
                        time.sleep(min(2**attempt, 8))
                if not ok:
                    raise _ExecutionFailure("MODEL_CACHE_MISS_DOWNLOAD_FAILED", model_key)
        return acquired

    def release_after_task(self, task_id: str, model_keys: list[str]) -> None:
        if not model_keys:
            return
        with self._lock:
            for model_key in model_keys:
                self._usage_guard.release_ref(model_key=model_key, task_id=task_id)
                entry = self._entries.get(model_key)
                if entry is not None:
                    entry.last_access_ts = time.time()
                    entry.expire_at_ts = entry.last_access_ts + int(self.settings.worker.MODEL_CACHE_DEFAULT_TTL_SEC)
                    self._save_entry(entry)

    def resolve_model_for_workflow(self, workflow_json: dict) -> dict:
        if self._hash_index is None:
            return workflow_json
        result = json.loads(json.dumps(workflow_json, ensure_ascii=False))
        required = self._parse_required_models(result)
        if not required:
            return result
        replacements: dict[str, str] = {}
        for model_key in required:
            file_hash = self._expected_sha256(model_key)
            if not file_hash:
                continue
            entry = self._hash_index.get_by_hash(file_hash)
            if entry is None:
                continue
            if not entry.local_path.exists():
                continue
            parts = model_key.rsplit(":", 1)
            if len(parts) == 2:
                original_name = parts[0].rsplit("/", 1)[-1] if "/" in parts[0] else parts[0]
            else:
                original_name = model_key.rsplit("/", 1)[-1] if "/" in model_key else model_key
            if entry.model_name != original_name:
                replacements[original_name] = entry.model_name
        if not replacements:
            return result
        result_str = json.dumps(result, ensure_ascii=False)
        for old_name, new_name in replacements.items():
            result_str = result_str.replace(f'"{old_name}"', f'"{new_name}"')
        return json.loads(result_str)

    def _evict_model_locked(self, model_key: str) -> bool:
        entry = self._entries.get(model_key)
        if entry is None:
            self._remove_entry(model_key)
            return False
        if self._evictor.evict(model_key):
            try:
                entry.path.unlink(missing_ok=True)
            except Exception:
                pass
            self._remove_entry(model_key)
            return True
        return False

    def cleanup_cold_entries(self) -> int:
        now = time.time()
        interval = max(30, min(300, int(self.settings.worker.MODEL_CACHE_DEFAULT_TTL_SEC / 4)))
        with self._lock:
            if now - self._last_cold_cleanup_ts < interval:
                return 0
            self._last_cold_cleanup_ts = now
            removed = 0
            for model_key, entry in list(self._entries.items()):
                state = self._usage_guard._states.get(model_key)
                ref_count = int(state.ref_count) if state is not None else 0
                if ref_count > 0:
                    continue
                if entry.expire_at_ts > now:
                    continue
                if self._evict_model_locked(model_key):
                    removed += 1
            return removed

    def evict_if_needed(self) -> None:
        with self._lock:
            max_bytes = int(self.settings.worker.MODEL_CACHE_MAX_BYTES)
            high = int(max_bytes * float(self.settings.worker.MODEL_CACHE_HIGH_WATERMARK))
            low = int(max_bytes * float(self.settings.worker.MODEL_CACHE_LOW_WATERMARK))
            used = sum(int(item.size_bytes) for item in self._entries.values())
            if used <= high:
                return
            for model_key in self._evictor.select_candidates(used - low):
                entry = self._entries.get(model_key)
                if entry is None:
                    self._remove_entry(model_key)
                    continue
                if self._evict_model_locked(model_key):
                    used -= int(entry.size_bytes)
                    if used <= low:
                        break

    def heartbeat_payload(self) -> tuple[list[dict], int, float, bool]:
        self.cleanup_cold_entries()
        with self._lock:
            models: list[dict] = []
            total_bytes = 0
            pinned_bytes = 0
            for model_key, entry in self._entries.items():
                state = self._usage_guard._states.get(model_key)
                ref_count = int(state.ref_count) if state is not None else 0
                pin = bool(state.pin) if state is not None else False
                total_bytes += int(entry.size_bytes)
                if pin:
                    pinned_bytes += int(entry.size_bytes)
                models.append(
                    {
                        "model_key": model_key,
                        "status": entry.status,
                        "ref_count": ref_count,
                        "pin": pin,
                        "size_bytes": int(entry.size_bytes),
                        "last_access_at": isoformat_utc8(datetime.fromtimestamp(entry.last_access_ts, tz=UTC8)),
                        "source": "heartbeat",
                    }
                )
            max_bytes = max(1, int(self.settings.worker.MODEL_CACHE_MAX_BYTES))
            pinned_ratio = min(1.0, pinned_bytes / max_bytes)
            cache_full = total_bytes > int(max_bytes * float(self.settings.worker.MODEL_CACHE_HIGH_WATERMARK))
            return models, pinned_bytes, pinned_ratio, cache_full

    def sync_cache_consistency(self) -> dict:
        now = time.time()
        ttl_sec = int(self.settings.worker.MODEL_CACHE_DEFAULT_TTL_SEC)
        added_count = 0
        removed_count = 0
        
        with self._lock:
            for model_key, entry in list(self._entries.items()):
                if not entry.path.exists() or not entry.path.is_file():
                    self._remove_entry(model_key)
                    removed_count += 1
                    logger.info(f"Removed stale cache entry: {model_key}")
            
            existing_files: set[str] = set()
            for cache_file in self.cache_root.rglob("*"):
                if not cache_file.is_file():
                    continue
                if cache_file.suffix.lower() in {".tmp"}:
                    continue
                try:
                    relative_path = cache_file.relative_to(self.cache_root)
                    model_key = str(relative_path).replace("\\", "/")
                    existing_files.add(model_key)
                except Exception:
                    continue
            
            for model_key in existing_files:
                if model_key in self._entries:
                    continue
                cache_path = self.cache_root / model_key
                if not cache_path.exists():
                    continue
                try:
                    stat = cache_path.stat()
                    entry = _ModelCacheEntry(
                        model_key=model_key,
                        path=cache_path,
                        size_bytes=int(stat.st_size),
                        last_access_ts=now,
                        expire_at_ts=now + ttl_sec,
                        status="ready",
                    )
                    self._save_entry(entry)
                    added_count += 1
                    logger.info(f"Added missing cache entry: {model_key}")
                except Exception as e:
                    logger.warning(f"Failed to add cache entry for {model_key}: {e}")
        
        return {"added": added_count, "removed": removed_count}

    def verify_model_exists(self, model_key: str) -> bool:
        with self._lock:
            entry = self._entries.get(model_key)
            if entry is None:
                return False
            return entry.path.exists() and entry.path.is_file()

    def ensure_model_cached(self, model_key: str) -> Path:
        cache_path = self._cache_path(model_key)
        expected = self._expected_sha256(model_key)
        
        if self._is_valid(cache_path, expected):
            now = time.time()
            stat = cache_path.stat()
            with self._lock:
                self._save_entry(
                    _ModelCacheEntry(
                        model_key=model_key,
                        path=cache_path,
                        size_bytes=int(stat.st_size),
                        last_access_ts=now,
                        expire_at_ts=now + int(self.settings.worker.MODEL_CACHE_DEFAULT_TTL_SEC),
                        status="ready",
                    )
                )
            return cache_path
        
        return self._download_to_cache(model_key)


class _MasterClient:
    def __init__(self, *, base_url: str, worker_token: str, timeout_sec: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.worker_token = worker_token
        self.timeout_sec = timeout_sec

    def _headers(self) -> dict[str, str]:
        return {"x-worker-token": self.worker_token}

    def register(
        self,
        *,
        worker_id: str,
        hostname: str,
        ip: str,
        max_concurrency: int,
        gpus: list[dict],
        input_delivery_mode: str | None = None,
        model_delivery_mode: str | None = None,
    ) -> dict:
        url = _join_url(self.base_url, "/internal/v1/worker/register")
        payload = {
            "worker_id": worker_id,
            "hostname": hostname,
            "ip": ip,
            "max_concurrency": max_concurrency,
            "gpus": gpus,
        }
        if input_delivery_mode is not None:
            payload["input_delivery_mode"] = input_delivery_mode
        if model_delivery_mode is not None:
            payload["model_delivery_mode"] = model_delivery_mode
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("register", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        return data or {}

    def heartbeat(
        self,
        *,
        worker_id: str,
        status: str | None = None,
        gpus: list[dict] | None = None,
        model_cache_items: list[dict] | None = None,
        pinned_bytes: int,
        pinned_ratio: float,
        cache_full: bool,
        gpu_state_version: int = 0,
        gpu_state_timestamp: str | None = None,
        gpu_state_signature: str | None = None,
    ) -> dict | None:
        url = _join_url(self.base_url, "/internal/v1/worker/heartbeat")
        payload = {
            "worker_id": worker_id,
            "status": status,
            "gpus": gpus,
            "model_cache_items": model_cache_items,
            "pinned_bytes": pinned_bytes,
            "pinned_ratio": pinned_ratio,
            "cache_full": cache_full,
            "gpu_state_version": int(gpu_state_version or 0),
            "gpu_state_timestamp": gpu_state_timestamp,
            "gpu_state_signature": gpu_state_signature,
        }
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("heartbeat", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        return data

    def report_state(
        self,
        *,
        worker_id: str,
        status: str,
        gpus: list[dict],
        model_cache_items: list[dict],
        pinned_bytes: int,
        pinned_ratio: float,
        cache_full: bool,
        gpu_state_version: int = 0,
        gpu_state_timestamp: str | None = None,
        gpu_state_signature: str | None = None,
    ) -> dict | None:
        url = _join_url(self.base_url, "/internal/v1/worker/state/report")
        payload = {
            "worker_id": worker_id,
            "status": status,
            "gpus": gpus,
            "model_cache_items": model_cache_items,
            "pinned_bytes": pinned_bytes,
            "pinned_ratio": pinned_ratio,
            "cache_full": cache_full,
            "gpu_state_version": int(gpu_state_version or 0),
            "gpu_state_timestamp": gpu_state_timestamp,
            "gpu_state_signature": gpu_state_signature,
        }
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("state_report", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        return data

    def push_gpu_state(
        self,
        *,
        worker_id: str,
        status: str,
        gpus: list[dict],
        model_cache_items: list[dict],
        pinned_bytes: int,
        pinned_ratio: float,
        cache_full: bool,
        gpu_state_version: int,
        gpu_state_timestamp: str,
        gpu_state_signature: str | None = None,
    ) -> dict | None:
        url = _join_url(self.base_url, "/internal/v1/worker/gpu-state/push")
        payload = {
            "worker_id": worker_id,
            "status": status,
            "gpus": gpus,
            "model_cache_items": model_cache_items,
            "pinned_bytes": pinned_bytes,
            "pinned_ratio": pinned_ratio,
            "cache_full": cache_full,
            "gpu_state_version": int(gpu_state_version or 0),
            "gpu_state_timestamp": gpu_state_timestamp,
            "gpu_state_signature": gpu_state_signature,
        }
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("push_gpu_state", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        return data

    def poll(self, *, worker_id: str) -> dict | None:
        url = _join_url(self.base_url, "/internal/v1/worker/poll")
        payload = {"worker_id": worker_id}
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("poll", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        return data

    def ack_dispatch(self, *, worker_id: str, items: list[dict]) -> dict | None:
        url = _join_url(self.base_url, "/internal/v1/worker/task/ack")
        payload = {"worker_id": worker_id, "items": items}
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("ack_dispatch", resp)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        return data

    def report(
        self,
        *,
        worker_id: str,
        task_id: str,
        status: str,
        progress: int | None = None,
        outputs: list[dict] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        node_errors: dict | None = None,
        remote_task_id: str | None = None,
    ) -> None:
        url = _join_url(self.base_url, f"/internal/v1/worker/task/{task_id}/report")
        payload = {
            "worker_id": worker_id,
            "status": status,
            "progress": progress,
            "outputs": outputs,
            "error_code": error_code,
            "error_message": error_message,
            "node_errors": node_errors,
            "remote_task_id": remote_task_id,
        }
        resp = _http_request_json(
            method="POST",
            url=url,
            payload=payload,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("report", resp)

    def upload_output(self, *, task_id: str, filename: str, data: bytes) -> dict | None:
        url = _join_url(self.base_url, f"/internal/v1/worker/task/{task_id}/output/upload?filename={urllib.parse.quote(filename)}")
        resp = _http_upload_file(
            url=url,
            filename=filename,
            data=data,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            _raise_master_client_error("upload_output", resp)
        return (resp.data or {}).get("data") if isinstance(resp.data, dict) else None

    def get_task_status(self, task_id: str) -> str | None:
        url = _join_url(self.base_url, f"/api/v1/task/{task_id}")
        resp = _http_request_json(
            method="GET",
            url=url,
            payload=None,
            headers=self._headers(),
            timeout_sec=self.timeout_sec,
        )
        if resp.status >= 400:
            return None
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            return None
        status = data.get("status")
        return str(status) if status is not None else None

    def download_input_file(self, *, task_id: str, filename: str) -> bytes:
        safe_name = PurePath(filename).name
        if not safe_name or safe_name != filename or ".." in PurePath(filename).parts:
            raise RuntimeError("invalid_input_filename")
        task_part = urllib.parse.quote(str(task_id).strip(), safe="")
        file_part = urllib.parse.quote(safe_name, safe="")
        url = _join_url(self.base_url, f"/internal/file/{task_part}/{file_part}?kind=input")
        req = urllib.request.Request(url=url, method="GET")
        headers = self._headers()
        for k, v in headers.items():
            if v:
                req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return resp.read()

    def download_model(self, *, relative_path: str) -> bytes:
        safe_relative = relative_path.strip().replace("\\", "/").lstrip("/")
        if not safe_relative or ".." in safe_relative.split("/"):
            raise RuntimeError("invalid_model_relative_path")
        path_part = urllib.parse.quote(safe_relative, safe="")
        url = _join_url(self.base_url, f"/internal/model/{path_part}")
        req = urllib.request.Request(url=url, method="GET")
        headers = self._headers()
        for k, v in headers.items():
            if v:
                req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            return resp.read()


class _ComfyWebAppClient:
    def __init__(self, *, base_url: str, timeout_sec: int) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_sec = timeout_sec

    def create_webapp(self, *, name: str, workflow: dict) -> str:
        url = _join_url(self.base_url, "/api/webapp/create")
        payload = {"name": name, "description": "", "workflow": workflow}
        resp = _http_request_json(method="POST", url=url, payload=payload, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            raise _ExecutionFailure("WEBAPP_CREATE_FAILED", f"status={resp.status}:{resp.raw[:200]!r}")
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict) or not data.get("id"):
            raise RuntimeError("comfy_create_invalid_response")
        return str(data["id"])

    def run_webapp(
        self, *, webapp_id: str, node_info_list: list[dict], api_key: str, temp_files: list[str] | None = None, skip_file_content_restore: bool = False, client_id: str | None = None
    ) -> str:
        url = _join_url(self.base_url, "/api/webapp/run")
        payload = {
            "webappId": webapp_id,
            "nodeInfoList": node_info_list,
            "apiKey": api_key or None,
            "tempFiles": temp_files or [],
            "skipFileContentRestore": skip_file_content_restore,
            "clientId": client_id,
        }
        resp = _http_request_json(method="POST", url=url, payload=payload, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            detail = f"status={resp.status}:{resp.raw[:2000]!r}"
            node_errors = _response_node_errors(resp)
            if resp.status in {408, 504}:
                raise _ExecutionFailure("WEBAPP_RUN_TIMEOUT", detail, node_errors=node_errors)
            raise _ExecutionFailure("WEBAPP_RUN_FAILED", detail, node_errors=node_errors)
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict):
            code = str((resp.data or {}).get("code") or "").strip() if isinstance(resp.data, dict) else ""
            message = str((resp.data or {}).get("message") or "").strip() if isinstance(resp.data, dict) else ""
            detail = f"code={code};message={message};raw={resp.raw[:200]!r}"
            raise _ExecutionFailure("WEBAPP_RUN_INVALID_RESPONSE", detail)
        raw_task_id = data.get("taskId")
        task_id = str(raw_task_id or "").strip()
        if not task_id:
            code = str((resp.data or {}).get("code") or "").strip() if isinstance(resp.data, dict) else ""
            message = str((resp.data or {}).get("message") or "").strip() if isinstance(resp.data, dict) else ""
            detail = f"code={code};message={message};raw={resp.raw[:200]!r}"
            raise _ExecutionFailure("WEBAPP_RUN_INVALID_RESPONSE", detail)
        return task_id

    def restore_file(self, *, file_content_b64: str, original_filename: str) -> str:
        url = _join_url(self.base_url, "/api/webapp/restore-file")
        payload = {"fileContent": file_content_b64, "originalFilename": original_filename}
        resp = _http_request_json(method="POST", url=url, payload=payload, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            if resp.status in {408, 504}:
                raise _ExecutionFailure("RESTORE_FILE_TIMEOUT", f"status={resp.status}:{resp.raw[:200]!r}")
            raise _ExecutionFailure("RESTORE_FILE_FAILED", f"status={resp.status}:{resp.raw[:200]!r}")
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        if not isinstance(data, dict) or not data.get("filename"):
            raise RuntimeError("comfy_restore_invalid_response")
        return str(data["filename"])

    def get_task(self, *, task_id: str) -> dict | None:
        url = _join_url(self.base_url, f"/api/webapp/task/{task_id}")
        resp = _http_request_json(method="GET", url=url, payload=None, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            return None
        data = (resp.data or {}).get("data") if isinstance(resp.data, dict) else None
        return data if isinstance(data, dict) else None

    def cancel_task(self, *, task_id: str) -> None:
        url = _join_url(self.base_url, f"/api/webapp/task/{task_id}/cancel")
        resp = _http_request_json(method="POST", url=url, payload={}, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            raise _ExecutionFailure("WEBAPP_CANCEL_FAILED", f"status={resp.status}:{resp.raw[:200]!r}")

    def download_output_file(self, *, task_id: str, filename: str, subfolder: str = "", output_type: str = "output") -> bytes:
        safe_name = PurePath(filename).name
        if not safe_name or safe_name != filename or ".." in PurePath(filename).parts:
            raise RuntimeError("invalid_output_filename")
        url = _join_url(self.base_url, f"/api/webapp/task/{task_id}/download/{safe_name}")
        return _http_request_bytes(url=url, timeout_sec=self.timeout_sec)

    def delete_task(self, *, task_id: str) -> None:
        url = _join_url(self.base_url, f"/api/webapp/task/{task_id}")
        resp = _http_request_json(method="DELETE", url=url, payload=None, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400:
            logger.warning(f"delete_task_failed: status={resp.status}")
        else:
            logger.info(f"delete_task_success: task_id={task_id}")

    def get_system_config(self) -> dict | None:
        url = _join_url(self.base_url, "/api/system/config")
        resp = _http_request_json(method="GET", url=url, payload=None, headers=None, timeout_sec=self.timeout_sec)
        if resp.status >= 400 or not isinstance(resp.data, dict):
            return None
        return resp.data

    def get_models_path(self) -> str | None:
        config = self.get_system_config()
        if not config:
            return None
        data = config.get("data")
        if not isinstance(data, dict):
            return None
        paths = data.get("paths")
        if not isinstance(paths, dict):
            return None
        models = paths.get("models")
        if not isinstance(models, dict):
            return None
        actual = models.get("actual")
        if isinstance(actual, str) and actual.strip():
            return actual.strip()
        return None


def _safe_task_filename(filename: str, error_code: str) -> str:
    safe_name = PurePath(filename).name
    if not safe_name or safe_name != filename or ".." in PurePath(filename).parts:
        raise _ExecutionFailure(error_code, filename)
    return safe_name


def _build_inline_input_filename(node_id: str, field_name: str, original_filename: str) -> str:
    def _sanitize(value: str) -> str:
        return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in value) or "value"

    original_safe = _safe_task_filename(original_filename, "INVALID_INLINE_IMAGE_FILENAME")
    return f"{_sanitize(node_id)}_{_sanitize(field_name)}_{original_safe}"


def _synthesize_inline_image_inputs(
    *,
    task_id: str,
    node_info_list: list[dict],
) -> list[dict]:
    synthesized: list[dict] = []
    for item in node_info_list:
        if not isinstance(item, dict):
            continue
        field_type = str(item.get("fieldType") or "").strip().upper()
        file_content = item.get("fileContent")
        if field_type != "IMAGE" or not isinstance(file_content, str) or not file_content.strip():
            continue
        node_id = str(item.get("nodeId", "")).strip()
        field_name = str(item.get("fieldName", "")).strip()
        if not node_id or not field_name:
            raise _ExecutionFailure("INVALID_INLINE_IMAGE_FIELD", f"task_id={task_id}")
        original_filename = str(item.get("originalFilename") or item.get("fieldValue") or "image.png").strip()
        safe_original = _safe_task_filename(original_filename, "INVALID_INLINE_IMAGE_FILENAME")
        try:
            file_bytes = base64.b64decode(file_content.encode("utf-8"), validate=True)
        except Exception as exc:
            raise _ExecutionFailure("INVALID_INLINE_IMAGE_FILE_CONTENT", f"task_id={task_id}:{field_name}") from exc
        synthesized.append(
            {
                "nodeId": node_id,
                "fieldName": field_name,
                "fileName": _build_inline_input_filename(node_id, field_name, safe_original),
                "originalFilename": safe_original,
                "_file_bytes": file_bytes,
            }
        )
    return synthesized


@dataclass(frozen=True)
class _TaskConfig:
    master: _MasterClient
    comfy: _ComfyWebAppClient
    ws_client: _ComfyWebSocketClient | None
    worker_id: str
    task_id: str
    workflow_json: dict
    webapp_id: str | None
    webapp_node_info: list[dict]
    input_files: list[dict]
    comfy_api_key: str
    input_delivery_mode: str
    model_cache_runtime: _ModelCacheRuntime
    webapp_bindings: _WebappBindingStore
    settings: Any
    gateway: Any
    run_retry_times: int
    status_poll_interval_sec: int
    run_timeout_sec: int
    output_download_retry_times: int


@dataclass
class _TaskRuntime:
    acquired_models: list[str] = field(default_factory=list)
    task_input_files: list[dict] = field(default_factory=list)
    remote_task_id: str | None = None
    target_webapp_id: str = ""
    workflow_hash: str = ""
    mode: str = "path_mount"


class _InputDeliveryStrategy(Protocol):
    def deliver(
        self, task_id: str, filename: str, file_bytes: bytes, original_filename: str, gateway
    ) -> tuple[str, str | None]:
        ...


class _PathMountStrategy:
    def deliver(
        self, task_id: str, filename: str, file_bytes: bytes, original_filename: str, gateway
    ) -> tuple[str, None]:
        return _safe_task_filename(filename, "INVALID_INPUT_FILENAME"), None


class _NodeInfoBase64Strategy:
    def deliver(
        self, task_id: str, filename: str, file_bytes: bytes, original_filename: str, gateway
    ) -> tuple[str, str]:
        return filename, filename


def _create_input_strategy(mode: str, comfy: _ComfyWebAppClient) -> _InputDeliveryStrategy:
    if mode == "path_mount":
        return _PathMountStrategy()
    return _NodeInfoBase64Strategy()


def _push_runtime_state(cfg: _TaskConfig) -> None:
    try:
        model_cache_items, pinned_bytes, pinned_ratio, cache_full = cfg.model_cache_runtime.heartbeat_payload()
        ratio_hit = float(pinned_ratio) >= float(cfg.settings.api.CACHE_PINNED_ALERT_RATIO)
        bytes_threshold = int(cfg.settings.api.CACHE_PINNED_ALERT_BYTES)
        bytes_hit = bytes_threshold > 0 and int(pinned_bytes) >= bytes_threshold
        status = "cache_blocked" if bool(cache_full or ratio_hit or bytes_hit) else "online"
        cfg.master.report_state(
            worker_id=cfg.worker_id,
            status=status,
            gpus=_collect_gpus(),
            model_cache_items=model_cache_items,
            pinned_bytes=int(pinned_bytes),
            pinned_ratio=float(pinned_ratio),
            cache_full=bool(cache_full),
        )
    except Exception:
        pass


def _process_single_input(
    item: dict,
    node_info_list: list[dict],
    strategy: _InputDeliveryStrategy,
    cfg: _TaskConfig,
) -> str | None:
    node_id = str(item.get("nodeId", "")).strip()
    field_name = item.get("fieldName")
    file_name = str(item.get("fileName", "")).strip()
    if not node_id or not file_name:
        raise RuntimeError("invalid_input_files")
    if not field_name:
        raise RuntimeError("input_file_fieldName_required")
    safe_name = _safe_task_filename(file_name, "INVALID_INPUT_FILENAME")
    original_filename = str(item.get("originalFilename") or safe_name).strip()
    safe_original_name = _safe_task_filename(original_filename, "INVALID_INLINE_IMAGE_FILENAME")

    existing = next(
        (
            e
            for e in node_info_list
            if str(e.get("nodeId", "")).strip() == node_id
            and str(e.get("fieldName", "")).strip() == str(field_name)
        ),
        None,
    )

    file_bytes = item.get("_file_bytes")
    if file_bytes is None and not isinstance(strategy, _PathMountStrategy):
        raise RuntimeError(f"input_file_missing_content: {safe_name}")

    field_value, temp_file = strategy.deliver(
        cfg.task_id, safe_name, file_bytes or b"", safe_original_name, cfg.gateway
    )

    payload: dict = {"nodeId": node_id, "fieldName": str(field_name), "fieldType": "IMAGE", "fieldValue": field_value}
    if temp_file and isinstance(strategy, _NodeInfoBase64Strategy):
        payload["fileContent"] = base64.b64encode(file_bytes).decode("utf-8")
        payload["originalFilename"] = safe_original_name

    if existing is None:
        node_info_list.append(payload)
    else:
        existing.pop("fileContent", None)
        existing.pop("originalFilename", None)
        existing.update(payload)

    return temp_file


def _prepare_input_files(cfg: _TaskConfig, rt: _TaskRuntime, node_info_list: list[dict]) -> list[str]:
    synthesized = _synthesize_inline_image_inputs(task_id=cfg.task_id, node_info_list=node_info_list)
    if rt.mode == "path_mount":
        rt.task_input_files = [dict(item) for item in (cfg.input_files or []) if isinstance(item, dict)] + synthesized
    else:
        rt.task_input_files = synthesized

    strategy = _create_input_strategy(rt.mode, cfg.comfy)
    temp_files: list[str] = []

    for item in rt.task_input_files:
        temp_file = _process_single_input(item, node_info_list, strategy, cfg)
        if temp_file:
            temp_files.append(temp_file)

    return temp_files


def _submit_webapp_task(
    cfg: _TaskConfig, rt: _TaskRuntime, node_info_list: list[dict], temp_files: list[str]
) -> str:
    skip_file_content_restore = rt.mode == "path_mount"
    run_errors: list[str] = []
    run_node_errors: dict = {}
    for attempt in range(cfg.run_retry_times + 1):
        try:
            return cfg.comfy.run_webapp(
                webapp_id=str(rt.target_webapp_id),
                node_info_list=node_info_list,
                api_key=cfg.comfy_api_key,
                temp_files=temp_files,
                skip_file_content_restore=skip_file_content_restore,
                client_id=cfg.worker_id,
            )
        except _ExecutionFailure as exc:
            if cfg.webapp_id and exc.error_code == "WEBAPP_RUN_FAILED":
                run_errors.append(f"attempt {attempt + 1}: {exc.error_message}")
                if exc.node_errors:
                    run_node_errors.update(exc.node_errors)
                logger.warning(
                    "webapp_run_failed_retry",
                    extra={
                        "event": "webapp_run_failed_retry",
                        "task_id": cfg.task_id,
                        "worker_id": cfg.worker_id,
                        "webapp_id": cfg.webapp_id,
                        "target_webapp_id": rt.target_webapp_id,
                        "attempt": attempt,
                        "max_attempts": cfg.run_retry_times + 1,
                        "error_code": exc.error_code,
                        "error_message": exc.error_message,
                    },
                )
                rt.target_webapp_id = cfg.comfy.create_webapp(
                    name=f"webapp-{cfg.webapp_id}", workflow=cfg.workflow_json
                )
                cfg.webapp_bindings.bind(cfg.webapp_id, rt.target_webapp_id, rt.workflow_hash)
                continue
            raise
        except Exception as exc:
            if not _is_retryable_io_error(exc):
                raise
            if attempt >= cfg.run_retry_times:
                raise _ExecutionFailure("WEBAPP_RUN_TIMEOUT", str(exc)) from exc
            time.sleep(min(2**attempt, 8))
    max_attempts = cfg.run_retry_times + 1
    detail = "; ".join(run_errors) if run_errors else "no remote task id returned"
    error_message = f"webapp run failed after {max_attempts} attempts: {detail}"
    logger.error(
        "webapp_run_exhausted",
        extra={
            "event": "webapp_run_exhausted",
            "task_id": cfg.task_id,
            "worker_id": cfg.worker_id,
            "webapp_id": cfg.webapp_id,
            "target_webapp_id": rt.target_webapp_id,
            "max_attempts": max_attempts,
            "error_message": error_message,
        },
    )
    raise _ExecutionFailure("WEBAPP_RUN_FAILED", error_message, node_errors=run_node_errors or None)


def _download_outputs(cfg: _TaskConfig, remote_task_id: str, output_files: list[dict]) -> list[dict]:
    outputs: list[dict] = []
    for out in output_files:
        if not isinstance(out, dict):
            continue
        filename = str(out.get("savedFilename") or out.get("filename") or "").strip()
        if not filename:
            continue
        subfolder = str(out.get("subfolder", "")).strip()
        output_type = str(out.get("type", "output")).strip() or "output"
        data: bytes | None = None
        for attempt in range(cfg.output_download_retry_times + 1):
            try:
                data = cfg.comfy.download_output_file(task_id=remote_task_id, filename=filename, subfolder=subfolder, output_type=output_type)
                break
            except Exception as exc:
                if not _is_retryable_io_error(exc):
                    raise
                if attempt >= cfg.output_download_retry_times:
                    raise _ExecutionFailure("OUTPUT_DOWNLOAD_TIMEOUT", str(exc)) from exc
                time.sleep(min(2**attempt, 8))
        if data is None:
            raise _ExecutionFailure("OUTPUT_DOWNLOAD_TIMEOUT", f"filename={filename}")
        safe_name = PurePath(filename).name
        cfg.master.upload_output(task_id=cfg.task_id, filename=safe_name, data=data)
        outputs.append(
            {
                "filename": safe_name,
                "url": f"/api/v1/task/{cfg.task_id}/output/{safe_name}",
                "size_bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        )
    return outputs


def _collect_outputs_path_mount(cfg: _TaskConfig, remote_task_id: str) -> list[dict]:
    outputs: list[dict] = []
    if hasattr(cfg.gateway, "rename_output_dir"):
        cfg.gateway.rename_output_dir(remote_task_id, cfg.task_id)
    if hasattr(cfg.gateway, "list_output_files"):
        for f in cfg.gateway.list_output_files(cfg.task_id):
            outputs.append(
                {
                    "filename": f["filename"],
                    "url": f"/api/v1/task/{cfg.task_id}/output/{f['filename']}",
                    "size_bytes": f["size_bytes"],
                    "sha256": None,
                }
            )
    return outputs


def _finalize_task(
    cfg: _TaskConfig,
    rt: _TaskRuntime,
    status: str,
    progress: int = 0,
    outputs: list[dict] | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    node_errors: dict | None = None,
) -> None:
    cfg.master.report(
        worker_id=cfg.worker_id,
        task_id=cfg.task_id,
        status=status,
        progress=progress,
        outputs=outputs,
        error_code=error_code,
        error_message=error_message,
        node_errors=node_errors,
    )
    if rt.remote_task_id:
        should_delete = status != "completed" or (outputs and len(outputs) > 0)
        if should_delete:
            try:
                cfg.comfy.delete_task(task_id=rt.remote_task_id)
            except Exception:
                pass
        elif status == "completed":
            logger.warning(
                "webapp_task_kept_no_outputs",
                extra={
                    "event": "webapp_task_kept_no_outputs",
                    "task_id": cfg.task_id,
                    "remote_task_id": rt.remote_task_id,
                    "worker_id": cfg.worker_id,
                },
            )


def _collect_node_errors(*sources: dict | None) -> dict | None:
    """从多个来源（ws_status、remote task 等）收集节点错误信息。"""
    errors: dict = {}
    for source in sources:
        if not source:
            continue
        ne = source.get("node_errors")
        if isinstance(ne, dict):
            errors.update(ne)
        elif isinstance(ne, list):
            errors.setdefault("_errors", []).extend(x for x in ne if isinstance(x, dict))
    return errors if errors else None


def _poll_task_status(cfg: _TaskConfig, rt: _TaskRuntime) -> None:
    last_report_at = 0.0
    last_cancel_check_at = 0.0
    status_deadline = time.time() + cfg.run_timeout_sec
    use_ws = cfg.ws_client and cfg.ws_client.is_connected()
    ws_event = None

    if use_ws and rt.remote_task_id:
        ws_event = cfg.ws_client.register_task(rt.remote_task_id)

    try:
        while True:
            now = time.time()
            if now - last_cancel_check_at >= 5:
                current = cfg.master.get_task_status(cfg.task_id)
                last_cancel_check_at = now
                if current in {"cancelled", "cancelling"}:
                    try:
                        cfg.comfy.cancel_task(task_id=rt.remote_task_id)
                    except Exception:
                        pass
                    _finalize_task(cfg, rt, "cancelled")
                    return

            if use_ws and ws_event:
                if ws_event.wait(timeout=cfg.status_poll_interval_sec):
                    ws_status = cfg.ws_client.get_task_status(rt.remote_task_id) if rt.remote_task_id else None
                    if ws_status and ws_status.get("status") == "completed":
                        if rt.mode == "path_mount":
                            outputs = _collect_outputs_path_mount(cfg, rt.remote_task_id)
                        else:
                            ws_output_files = ws_status.get("outputFiles") or []
                            if ws_output_files:
                                outputs = _download_outputs(cfg, rt.remote_task_id, ws_output_files)
                            else:
                                remote = cfg.comfy.get_task(task_id=rt.remote_task_id) if rt.remote_task_id else None
                                outputs = _download_outputs(cfg, rt.remote_task_id, (remote or {}).get("outputFiles") or [])
                        logger.info(
                            "task_completed",
                            extra={
                                "event": "task_completed",
                                "task_id": cfg.task_id,
                                "worker_id": cfg.worker_id,
                                "outputs": len(outputs),
                                "via": "websocket",
                            },
                        )
                        _finalize_task(cfg, rt, "completed", progress=100, outputs=outputs, node_errors=_collect_node_errors(ws_status))
                        return
                    if ws_status and ws_status.get("status") == "failed":
                        error_msg = ws_status.get("error") or ws_status.get("errorMessage") or "webapp_task_done reported failure"
                        _finalize_task(cfg, rt, "failed", error_code="WEBAPP_TASK_FAILED", error_message=str(error_msg), node_errors=_collect_node_errors(ws_status))
                        return
                    ws_event.clear()
                    continue

            remote = cfg.comfy.get_task(task_id=rt.remote_task_id)
            if remote is None:
                if time.time() >= status_deadline:
                    raise _ExecutionFailure("WEBAPP_STATUS_TIMEOUT", f"task_id={rt.remote_task_id}")
                time.sleep(cfg.status_poll_interval_sec)
                continue

            remote_status = str(remote.get("status", "")).lower()
            remote_progress = remote.get("progress", 0.0)
            progress_int: int | None = None
            if isinstance(remote_progress, (int, float)):
                progress_int = max(0, min(99, int(float(remote_progress) * 100)))

            if progress_int is not None and now - last_report_at >= 2:
                cfg.master.report(worker_id=cfg.worker_id, task_id=cfg.task_id, status="running", progress=progress_int)
                last_report_at = now

            if remote_status in {"pending", "running"}:
                if time.time() >= status_deadline:
                    raise _ExecutionFailure("WEBAPP_STATUS_TIMEOUT", f"task_id={rt.remote_task_id}")
                time.sleep(cfg.status_poll_interval_sec)
                continue

            if remote_status == "completed":
                if rt.mode == "path_mount":
                    outputs = _collect_outputs_path_mount(cfg, rt.remote_task_id)
                else:
                    outputs = _download_outputs(cfg, rt.remote_task_id, remote.get("outputFiles") or [])
                logger.info(
                    "task_completed",
                    extra={
                        "event": "task_completed",
                        "task_id": cfg.task_id,
                        "worker_id": cfg.worker_id,
                        "outputs": len(outputs),
                        "via": "polling",
                    },
                )
                _finalize_task(cfg, rt, "completed", progress=100, outputs=outputs, node_errors=_collect_node_errors(remote, cfg.ws_client.get_task_status(rt.remote_task_id) if cfg.ws_client and rt.remote_task_id else None))
                return

            if remote_status in {"cancelled", "cancelling"}:
                logger.info(
                    "task_cancelled",
                    extra={"event": "task_cancelled", "task_id": cfg.task_id, "worker_id": cfg.worker_id},
                )
                _finalize_task(cfg, rt, "cancelled")
                return

            if remote_status == "failed":
                error_message = remote.get("error") or "comfy_task_failed"
                failed_reason = remote.get("failedReason")
                if failed_reason:
                    error_message = f"{error_message}:{failed_reason}"
                logger.warning(
                    "task_failed_remote",
                    extra={"event": "task_failed_remote", "task_id": cfg.task_id, "worker_id": cfg.worker_id},
                )
                _finalize_task(cfg, rt, "failed", error_code="COMFY_EXEC_FAILED", error_message=str(error_message), node_errors=_collect_node_errors(remote, cfg.ws_client.get_task_status(rt.remote_task_id) if cfg.ws_client and rt.remote_task_id else None))
                return

            raise RuntimeError(f"unknown_remote_status:{remote_status}")
    finally:
        if ws_event and rt.remote_task_id and cfg.ws_client:
            cfg.ws_client.unregister_task(rt.remote_task_id)


def _build_task_config(
    master: _MasterClient,
    comfy: _ComfyWebAppClient,
    ws_client: _ComfyWebSocketClient | None,
    worker_id: str,
    task_id: str,
    workflow_json: dict,
    webapp_id: str | None,
    webapp_node_info: list[dict],
    input_files: list[dict],
    comfy_api_key: str,
    input_delivery_mode: str,
    model_cache_runtime: _ModelCacheRuntime,
    webapp_bindings: _WebappBindingStore,
) -> _TaskConfig:
    settings = get_settings()
    return _TaskConfig(
        master=master,
        comfy=comfy,
        ws_client=ws_client,
        worker_id=worker_id,
        task_id=task_id,
        workflow_json=workflow_json,
        webapp_id=webapp_id,
        webapp_node_info=webapp_node_info,
        input_files=input_files,
        comfy_api_key=comfy_api_key,
        input_delivery_mode=input_delivery_mode,
        model_cache_runtime=model_cache_runtime,
        webapp_bindings=webapp_bindings,
        settings=settings,
        gateway=build_storage_gateway(settings),
        run_retry_times=max(0, int(settings.worker.WEBAPP_RUN_RETRY_TIMES)),
        status_poll_interval_sec=max(1, int(settings.worker.WEBAPP_STATUS_POLL_INTERVAL_SEC)),
        run_timeout_sec=max(30, int(settings.worker.WEBAPP_RUN_TIMEOUT_SEC)),
        output_download_retry_times=max(0, int(settings.worker.OUTPUT_DOWNLOAD_RETRY_TIMES)),
    )


def _prepare_webapp(cfg: _TaskConfig, rt: _TaskRuntime, workflow_json: dict) -> None:
    rt.workflow_hash = _compute_workflow_hash(workflow_json)
    if cfg.webapp_id:
        cached = cfg.webapp_bindings.get(cfg.webapp_id)
        if cached and cached[1] == rt.workflow_hash:
            rt.target_webapp_id = cached[0]
            return
        if cached:
            logger.info(
                "webapp_binding_stale",
                extra={
                    "event": "webapp_binding_stale",
                    "task_id": cfg.task_id,
                    "webapp_id": cfg.webapp_id,
                    "old_target_webapp_id": cached[0],
                },
            )
    rt.target_webapp_id = cfg.comfy.create_webapp(name=f"task-{cfg.task_id}", workflow=workflow_json)
    if cfg.webapp_id:
        cfg.webapp_bindings.bind(cfg.webapp_id, rt.target_webapp_id, rt.workflow_hash)


def _execute_one_task(
    *,
    master: _MasterClient,
    comfy: _ComfyWebAppClient,
    ws_client: _ComfyWebSocketClient | None,
    worker_id: str,
    task_id: str,
    workflow_json: dict,
    webapp_id: str | None,
    webapp_node_info: list[dict],
    input_files: list[dict],
    comfy_api_key: str,
    input_delivery_mode: str,
    model_cache_runtime: _ModelCacheRuntime,
    webapp_bindings: _WebappBindingStore,
) -> None:
    bind_task_id(task_id)
    bind_worker_id(worker_id)

    cfg = _build_task_config(
        master=master,
        comfy=comfy,
        ws_client=ws_client,
        worker_id=worker_id,
        task_id=task_id,
        workflow_json=workflow_json,
        webapp_id=webapp_id,
        webapp_node_info=webapp_node_info,
        input_files=input_files,
        comfy_api_key=comfy_api_key,
        input_delivery_mode=input_delivery_mode,
        model_cache_runtime=model_cache_runtime,
        webapp_bindings=webapp_bindings,
    )
    rt = _TaskRuntime()

    try:
        task_start_ts = time.time()
        logger.info("task_start", extra={"event": "task_start", "task_id": task_id, "worker_id": worker_id})
        current = master.get_task_status(task_id)
        if current in {"cancelled", "cancelling"}:
            _finalize_task(cfg, rt, "cancelled")
            return

        model_prepare_start = time.time()
        rt.acquired_models = model_cache_runtime.prepare_for_task(
            task_id=task_id, workflow_json=workflow_json, webapp_node_info=webapp_node_info
        )
        workflow_json = model_cache_runtime.resolve_model_for_workflow(workflow_json)
        model_cache_runtime.evict_if_needed()
        logger.info(
            "task_stage_timing",
            extra={
                "event": "task_stage_timing",
                "task_id": task_id,
                "stage": "model_prepare",
                "duration_ms": int((time.time() - model_prepare_start) * 1000),
            },
        )

        webapp_prepare_start = time.time()
        _prepare_webapp(cfg, rt, workflow_json)
        logger.info(
            "task_stage_timing",
            extra={
                "event": "task_stage_timing",
                "task_id": task_id,
                "stage": "webapp_prepare",
                "duration_ms": int((time.time() - webapp_prepare_start) * 1000),
            },
        )

        rt.mode = str(input_delivery_mode or "path_mount").strip().lower()
        if rt.mode not in {"path_mount", "nodeinfo_base64"}:
            raise RuntimeError(f"invalid_input_delivery_mode:{rt.mode}")

        input_prepare_start = time.time()
        node_info_list: list[dict] = [dict(item) for item in (webapp_node_info or []) if isinstance(item, dict)]
        temp_files = _prepare_input_files(cfg, rt, node_info_list)
        logger.info(
            "task_stage_timing",
            extra={
                "event": "task_stage_timing",
                "task_id": task_id,
                "stage": "input_prepare",
                "duration_ms": int((time.time() - input_prepare_start) * 1000),
                "temp_files_count": len(temp_files),
            },
        )

        submit_start = time.time()
        rt.remote_task_id = _submit_webapp_task(cfg, rt, node_info_list, temp_files)
        logger.info(
            "task_stage_timing",
            extra={
                "event": "task_stage_timing",
                "task_id": task_id,
                "stage": "submit_webapp",
                "duration_ms": int((time.time() - submit_start) * 1000),
            },
        )

        master.report(
            worker_id=worker_id, task_id=task_id, status="running", progress=1, remote_task_id=rt.remote_task_id
        )
        logger.info(
            "task_running",
            extra={
                "event": "task_running",
                "task_id": task_id,
                "worker_id": worker_id,
                "remote_task_id": rt.remote_task_id,
                "total_prepare_ms": int((time.time() - task_start_ts) * 1000),
            },
        )

        _poll_task_status(cfg, rt)

    except _ExecutionFailure as exc:
        logger.error(
            "task_failed_execution",
            extra={
                "event": "task_failed_execution",
                "task_id": task_id,
                "worker_id": worker_id,
                "error_code": exc.error_code,
            },
        )
        _finalize_task(cfg, rt, "failed", error_code=exc.error_code, error_message=exc.error_message, node_errors=exc.node_errors)
    except Exception as exc:
        logger.error(
            "task_failed_exception",
            extra={"event": "task_failed_exception", "task_id": task_id, "worker_id": worker_id},
        )
        _finalize_task(cfg, rt, "failed", error_code="WORKER_EXEC_EXCEPTION", error_message=str(exc))
    finally:
        cleanup_start = time.time()
        try:
            model_cache_runtime.release_after_task(task_id=task_id, model_keys=rt.acquired_models)
            model_cache_runtime.evict_if_needed()
        except Exception:
            pass
        release_ms = int((time.time() - cleanup_start) * 1000)
        logger.info(
            "task_finish",
            extra={
                "event": "task_finish",
                "task_id": task_id,
                "worker_id": worker_id,
                "release_ms": release_ms,
            },
        )
        bind_task_id(None)
        bind_worker_id(None)


def boot_worker() -> None:
    settings = get_settings()
    init_logging(settings.app.LOG_LEVEL, service="worker", env=settings.app.APP_ENV)
    if not settings.security.WORKER_TOKEN:
        raise ValueError("WORKER_TOKEN 缺失")
    if not settings.worker.MASTER_URL:
        raise ValueError("MASTER_URL 缺失")
    if not settings.worker.WORKER_ID:
        raise ValueError("WORKER_ID 缺失")
    if not settings.worker.COMFY_WEBAPP_URL:
        raise ValueError("COMFY_WEBAPP_URL 缺失")

    worker_id = settings.worker.WORKER_ID
    hostname = settings.worker.WORKER_HOSTNAME.strip() or socket.gethostname()
    ip = settings.worker.WORKER_IP.strip() or _guess_ip()
    master = _MasterClient(
        base_url=settings.worker.MASTER_URL,
        worker_token=settings.security.WORKER_TOKEN,
        timeout_sec=settings.http.READ_TIMEOUT_SEC,
    )
    comfy = _ComfyWebAppClient(base_url=settings.worker.COMFY_WEBAPP_URL, timeout_sec=settings.http.READ_TIMEOUT_SEC)
    ws_client = _ComfyWebSocketClient(base_url=settings.worker.COMFY_WEBAPP_URL, client_id=worker_id)
    ws_client.start()
    runtime_storage_root = (
        settings.worker.MODEL_CACHE_ROOT.strip()
    )
    runtime_state_path = Path(runtime_storage_root).joinpath("runtime_state.sqlite3")
    runtime_state_store = _WorkerRuntimeStateStore(runtime_state_path)
    model_hash_index_path = Path(runtime_storage_root).joinpath("model_hash_index.sqlite3")
    model_hash_index = ModelHashIndex(model_hash_index_path, Path(runtime_storage_root))
    model_cache_runtime = _ModelCacheRuntime(
        runtime_state_store,
        hash_index=model_hash_index,
        comfy_client=comfy,
        master_client=master,
        db_dsn=settings.db.DB_DSN,
    )
    webapp_bindings = _WebappBindingStore(runtime_state_store)

    gpu_state_lock = threading.Lock()
    gpu_state: dict[str, object] = {
        "version": 0,
        "timestamp": isoformat_utc8(now_utc8()),
        "signature": "",
        "gpus": [],
        "last_push_ts": 0.0,
        "last_verify_ts": 0.0,
        "mismatch_total": 0,
    }
    gpu_status_by_index: dict[int, dict[str, datetime | None]] = {}
    gpu_normal_utilization_percent = int(settings.scheduling.GPU_NORMAL_UTILIZATION_PERCENT)
    gpu_normal_sustained_sec = int(settings.scheduling.GPU_NORMAL_SUSTAINED_SEC)
    gpu_overload_memory_usage_percent = float(settings.scheduling.GPU_OVERLOAD_MEMORY_USAGE_PERCENT)
    gpu_overload_utilization_percent = int(settings.scheduling.GPU_OVERLOAD_UTILIZATION_PERCENT)
    gpu_overload_sustained_sec = int(settings.scheduling.GPU_OVERLOAD_SUSTAINED_SEC)

    def _gpu_signature(gpus: list[dict]) -> str:
        return json.dumps(gpus, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def _annotate_gpu_states(gpus: list[dict]) -> list[dict]:
        sampled_at = now_utc8()
        rows: list[dict] = []
        seen_gpu_indexes: set[int] = set()
        for default_index, gpu in enumerate(gpus):
            if not isinstance(gpu, dict):
                continue
            try:
                gpu_index = int(gpu.get("gpu_index", default_index))
            except Exception:
                gpu_index = default_index
            seen_gpu_indexes.add(gpu_index)
            prev_state = gpu_status_by_index.get(gpu_index) or {}
            prev_normal_since = prev_state.get("normal_since")
            prev_overload_since = prev_state.get("overload_since")
            utilization_percent = int(gpu.get("utilization_percent", 0) or 0)
            total_memory_mb = int(gpu.get("total_memory_mb", 0) or 0)
            used_memory_mb = int(gpu.get("used_memory_mb", 0) or 0)
            memory_usage_percent = ((used_memory_mb / total_memory_mb) * 100) if total_memory_mb > 0 else 0.0
            normal_condition_met = utilization_percent < gpu_normal_utilization_percent
            overload_condition_met = (
                total_memory_mb > 0
                and memory_usage_percent > gpu_overload_memory_usage_percent
                and utilization_percent > gpu_overload_utilization_percent
            )
            normal_since: datetime | None = prev_normal_since if isinstance(prev_normal_since, datetime) else None
            overload_since: datetime | None = prev_overload_since if isinstance(prev_overload_since, datetime) else None
            if normal_condition_met:
                normal_since = normal_since or sampled_at
            else:
                normal_since = None
            if overload_condition_met:
                overload_since = overload_since or sampled_at
            else:
                overload_since = None
            normal_duration_sec = (
                max(0, int((sampled_at - normal_since).total_seconds())) if normal_since is not None else 0
            )
            overload_duration_sec = (
                max(0, int((sampled_at - overload_since).total_seconds())) if overload_since is not None else 0
            )
            is_normal = normal_condition_met and normal_duration_sec >= gpu_normal_sustained_sec
            is_overloaded = overload_condition_met and overload_duration_sec >= gpu_overload_sustained_sec
            gpu_status_by_index[gpu_index] = {
                "normal_since": normal_since,
                "overload_since": overload_since,
            }
            next_gpu = dict(gpu)
            next_gpu["normal_since"] = isoformat_utc8(normal_since) if normal_since is not None else None
            next_gpu["overload_since"] = isoformat_utc8(overload_since) if overload_since is not None else None
            next_gpu["is_normal"] = bool(is_normal)
            next_gpu["is_overloaded"] = bool(is_overloaded)
            rows.append(next_gpu)
        stale_indexes = [idx for idx in gpu_status_by_index.keys() if idx not in seen_gpu_indexes]
        for idx in stale_indexes:
            gpu_status_by_index.pop(idx, None)
        return rows

    def _refresh_gpu_state(force: bool = False) -> tuple[dict, bool]:
        sampled = _annotate_gpu_states(_collect_gpus())
        signature = _gpu_signature(sampled)
        changed = False
        with gpu_state_lock:
            current_signature = str(gpu_state.get("signature") or "")
            raw_version = gpu_state.get("version", 0)
            version = int(raw_version) if isinstance(raw_version, (int, float, str)) else 0
            if force or signature != current_signature:
                changed = True
                version = version + 1
                gpu_state["version"] = version
                gpu_state["signature"] = signature
                gpu_state["gpus"] = sampled
            gpu_state["timestamp"] = isoformat_utc8(now_utc8())
            raw_gpus = gpu_state.get("gpus")
            current_gpus = raw_gpus if isinstance(raw_gpus, list) else []
            payload = {
                "gpus": list(current_gpus),
                "gpu_state_version": version,
                "gpu_state_timestamp": str(gpu_state.get("timestamp") or isoformat_utc8(now_utc8())),
                "gpu_state_signature": str(gpu_state.get("signature") or ""),
            }
        return payload, changed

    def register_worker(model_delivery_mode: str | None = None, input_delivery_mode: str | None = None) -> dict:
        snapshot, _ = _refresh_gpu_state(force=True)
        return master.register(
            worker_id=worker_id,
            hostname=hostname,
            ip=ip,
            max_concurrency=settings.worker.WORKER_MAX_CONCURRENCY,
            gpus=snapshot["gpus"] if isinstance(snapshot.get("gpus"), list) else [],
            input_delivery_mode=input_delivery_mode,
            model_delivery_mode=model_delivery_mode,
        )

    def _register_with_retry(model_delivery_mode: str | None = None, input_delivery_mode: str | None = None, purpose: str = "register") -> dict:
        retry_interval = 5
        attempt = 0
        while True:
            attempt += 1
            try:
                result = register_worker(
                    model_delivery_mode=model_delivery_mode,
                    input_delivery_mode=input_delivery_mode,
                )
                if attempt > 1:
                    logger.info(f"Master {purpose} succeeded on attempt {attempt}")
                return result
            except (urllib.error.URLError, ConnectionRefusedError, OSError) as exc:
                logger.warning(
                    f"Master unreachable during {purpose} (attempt {attempt}), "
                    f"retrying in {retry_interval}s: {exc}"
                )
            except _MasterClientError as exc:
                if exc.status >= 500:
                    logger.warning(
                        f"Master server error during {purpose} (attempt {attempt}), "
                        f"retrying in {retry_interval}s: {exc}"
                    )
                else:
                    raise
            except Exception as exc:
                logger.warning(
                    f"Unexpected error during {purpose} (attempt {attempt}), "
                    f"retrying in {retry_interval}s: {exc}"
                )
            time.sleep(retry_interval)

    reg_result = _register_with_retry(purpose="initial registration")
    model_sig = reg_result.get("model_storage_signature")
    input_sig = reg_result.get("input_storage_signature")
    if model_sig:
        model_cache_runtime.set_master_signature(model_sig)
    if model_sig and verify_model_storage_shared(model_sig):
        model_delivery_mode = "shared"
    else:
        model_delivery_mode = "local"
    model_cache_runtime.set_model_delivery_mode(model_delivery_mode)

    input_delivery_mode: str
    if input_sig and verify_input_storage_shared(input_sig):
        input_delivery_mode = "path_mount"
        logger.info("input storage shared, using path_mount mode")
    else:
        input_delivery_mode = "nodeinfo_base64"
        logger.info("input storage not shared, using nodeinfo_base64 mode")

    reg_result = _register_with_retry(
        model_delivery_mode=model_delivery_mode,
        input_delivery_mode=input_delivery_mode,
        purpose="registration with delivery modes",
    )

    stop = threading.Event()
    last_state_signature = ""
    running_tasks: set[str] = set()
    last_input_sig: dict | None = input_sig
    last_model_sig: dict | None = model_sig

    def _check_signature_change(heartbeat_data: dict | None) -> None:
        nonlocal input_delivery_mode, model_delivery_mode, last_input_sig, last_model_sig
        if not isinstance(heartbeat_data, dict):
            return
        new_input_sig = heartbeat_data.get("input_storage_signature")
        new_model_sig = heartbeat_data.get("model_storage_signature")
        input_changed = new_input_sig and new_input_sig != last_input_sig
        model_changed = new_model_sig and new_model_sig != last_model_sig
        if not input_changed and not model_changed:
            return
        logger.info("signature changed, re-verifying storage sharing")
        if input_changed:
            last_input_sig = new_input_sig
            if verify_input_storage_shared(new_input_sig):
                input_delivery_mode = "path_mount"
                logger.info("input storage now shared, using path_mount mode")
            else:
                input_delivery_mode = "nodeinfo_base64"
                logger.info("input storage not shared, using nodeinfo_base64 mode")
        if model_changed:
            last_model_sig = new_model_sig
            model_cache_runtime.set_master_signature(new_model_sig)
            if verify_model_storage_shared(new_model_sig):
                model_delivery_mode = "shared"
                logger.info("model storage now shared")
            else:
                model_delivery_mode = "local"
                logger.info("model storage not shared")
            model_cache_runtime.set_model_delivery_mode(model_delivery_mode)
        register_worker(model_delivery_mode=model_delivery_mode, input_delivery_mode=input_delivery_mode)

    def _resolve_worker_status(pinned_bytes: int, pinned_ratio: float, cache_full: bool) -> str:
        ratio_hit = pinned_ratio >= float(settings.api.CACHE_PINNED_ALERT_RATIO)
        bytes_threshold = int(settings.api.CACHE_PINNED_ALERT_BYTES)
        bytes_hit = bytes_threshold > 0 and pinned_bytes >= bytes_threshold
        return "cache_blocked" if bool(cache_full or ratio_hit or bytes_hit) else "online"

    def _build_state_payload() -> dict:
        model_cache_items, pinned_bytes, pinned_ratio, cache_full = model_cache_runtime.heartbeat_payload()
        snapshot, _ = _refresh_gpu_state(force=False)
        gpus = snapshot["gpus"] if isinstance(snapshot.get("gpus"), list) else []
        queue_info = ws_client.get_queue_info() if ws_client else {}
        exec_info = queue_info.get("exec_info", {})
        queue_remaining = int(exec_info.get("queue_remaining", 0))
        comfyui_running = queue_remaining > 0
        comfy_queue_task_count = queue_remaining
        enriched_gpus = []
        for gpu in gpus:
            if isinstance(gpu, dict):
                next_gpu = dict(gpu)
                next_gpu["comfyui_running"] = bool(comfyui_running)
                next_gpu["comfy_queue_task_count"] = int(comfy_queue_task_count)
                enriched_gpus.append(next_gpu)
        status = _resolve_worker_status(
            pinned_bytes=int(pinned_bytes),
            pinned_ratio=float(pinned_ratio),
            cache_full=bool(cache_full),
        )
        return {
            "worker_id": worker_id,
            "status": status,
            "gpus": enriched_gpus,
            "model_cache_items": model_cache_items,
            "pinned_bytes": int(pinned_bytes),
            "pinned_ratio": float(pinned_ratio),
            "cache_full": bool(cache_full),
            "gpu_state_version": int(snapshot.get("gpu_state_version", 0) or 0),
            "gpu_state_timestamp": str(snapshot.get("gpu_state_timestamp") or ""),
            "gpu_state_signature": str(snapshot.get("gpu_state_signature") or ""),
        }

    def _push_gpu_state_if_due(state_payload: dict, *, force: bool = False) -> None:
        now_ts = time.time()
        debounce_ms = max(0, int(settings.worker.GPU_STATE_PUSH_DEBOUNCE_MS))
        with gpu_state_lock:
            raw_last_push_ts = gpu_state.get("last_push_ts", 0.0)
            last_push_ts = float(raw_last_push_ts) if isinstance(raw_last_push_ts, (int, float, str)) else 0.0
            if not force and debounce_ms > 0 and (now_ts - last_push_ts) * 1000 < debounce_ms:
                return
            gpu_state["last_push_ts"] = now_ts
        push_data = _call_with_worker_reregister(
            lambda: master.push_gpu_state(
                worker_id=state_payload["worker_id"],
                status=state_payload["status"],
                gpus=state_payload["gpus"],
                model_cache_items=state_payload["model_cache_items"],
                pinned_bytes=state_payload["pinned_bytes"],
                pinned_ratio=state_payload["pinned_ratio"],
                cache_full=state_payload["cache_full"],
                gpu_state_version=state_payload["gpu_state_version"],
                gpu_state_timestamp=state_payload["gpu_state_timestamp"],
                gpu_state_signature=state_payload["gpu_state_signature"],
            ),
            register_worker,
        )
        if isinstance(push_data, dict):
            _handle_dispatch(push_data.get("dispatch"))

    def _start_task_from_dispatch(task: dict | None) -> bool:
        if not isinstance(task, dict):
            return False
        task_id = str(task.get("task_id", "")).strip()
        workflow_json = task.get("workflow_json")
        webapp_id = task.get("webapp_id")
        webapp_node_info = task.get("webapp_node_info") or []
        input_files = task.get("input_files") or []
        if not task_id or not isinstance(workflow_json, dict):
            return False
        running_tasks.add(task_id)
        thread = threading.Thread(
            target=_execute_one_task_wrapper,
            kwargs={
                "task_id": task_id,
                "master": master,
                "comfy": comfy,
                "ws_client": ws_client,
                "worker_id": worker_id,
                "workflow_json": workflow_json,
                "webapp_id": str(webapp_id).strip() if webapp_id else None,
                "webapp_node_info": webapp_node_info if isinstance(webapp_node_info, list) else [],
                "input_files": input_files,
                "comfy_api_key": settings.worker.COMFY_WEBAPP_API_KEY,
                "input_delivery_mode": input_delivery_mode,
                "model_cache_runtime": model_cache_runtime,
                "webapp_bindings": webapp_bindings,
            },
            daemon=True,
        )
        thread.start()
        return True

    def _execute_one_task_wrapper(task_id: str, **kwargs) -> None:
        try:
            _execute_one_task(task_id=task_id, **kwargs)
        finally:
            running_tasks.discard(task_id)
            state_payload = _build_state_payload()
            state_payload["current_task_count"] = len(running_tasks)
            master_ws_client.send_state_report(state_payload)

    def _handle_recover_tasks(recover_tasks: list[dict] | None) -> None:
        if not isinstance(recover_tasks, list) or not recover_tasks:
            return
        for item in recover_tasks:
            if not isinstance(item, dict):
                continue
            task_id = item.get("task_id")
            remote_task_id = item.get("remote_task_id")
            if not task_id or not remote_task_id:
                continue
            try:
                remote = comfy.get_task(task_id=str(remote_task_id))
                if remote is None:
                    master.report(
                        worker_id=worker_id,
                        task_id=str(task_id),
                        status="failed",
                        error_code="TASK_NOT_FOUND_IN_COMFYUI",
                        error_message=f"remote_task_id={remote_task_id} not found in comfyui",
                    )
                    continue
                remote_status = str(remote.get("status", "")).lower()
                if remote_status == "completed":
                    output_files = remote.get("outputFiles") or []
                    outputs: list[dict] = []
                    for out in output_files:
                        if not isinstance(out, dict):
                            continue
                        filename = str(out.get("savedFilename") or out.get("filename") or "").strip()
                        if not filename:
                            continue
                        outputs.append({
                            "filename": filename,
                            "url": f"/api/v1/task/{task_id}/output/{filename}",
                        })
                    master.report(
                        worker_id=worker_id,
                        task_id=str(task_id),
                        status="completed",
                        progress=100,
                        outputs=outputs,
                    )
                elif remote_status in {"cancelled", "cancelling"}:
                    master.report(worker_id=worker_id, task_id=str(task_id), status="cancelled", progress=0)
                elif remote_status == "failed":
                    master.report(
                        worker_id=worker_id,
                        task_id=str(task_id),
                        status="failed",
                        error_code="COMFYUI_TASK_FAILED",
                        error_message=remote.get("error") or "comfyui task failed",
                    )
                else:
                    master.report(
                        worker_id=worker_id,
                        task_id=str(task_id),
                        status="failed",
                        error_code="TASK_RECOVERY_UNKNOWN_STATUS",
                        error_message=f"remote_task_id={remote_task_id} status={remote_status}",
                    )
            except Exception:
                logger.exception("recover_task_failed", extra={"task_id": task_id, "remote_task_id": remote_task_id})

    def _handle_dispatch(dispatch: dict | None) -> None:
        if not isinstance(dispatch, dict):
            return
        recover_tasks = dispatch.get("recover_tasks")
        _handle_recover_tasks(recover_tasks)
        if str(dispatch.get("code", "")) != "OK":
            return

        task_items = dispatch.get("tasks")
        if not isinstance(task_items, list) or not task_items:
            maybe_single = dispatch.get("task")
            task_items = [maybe_single] if isinstance(maybe_single, dict) else []
        if not task_items:
            return
        ack_items: list[dict] = []
        base_ms = max(10, int(settings.worker.DISPATCH_START_RETRY_BASE_MS))
        max_retry = max(1, int(settings.worker.DISPATCH_START_MAX_RETRY))
        for task_item in task_items:
            task_id = str((task_item or {}).get("task_id", "")).strip()
            if not task_id:
                continue
            started = False
            last_reason = ""
            for attempt in range(1, max_retry + 1):
                started = _start_task_from_dispatch(task_item if isinstance(task_item, dict) else None)
                if started:
                    break
                last_reason = f"start_failed_attempt_{attempt}"
                if attempt < max_retry:
                    delay_sec = (base_ms * (2 ** (attempt - 1))) / 1000.0
                    stop.wait(delay_sec)
            ack_items.append(
                {
                    "task_id": int(task_id),
                    "accepted": bool(started),
                    "eta_sec": 1 if started else None,
                    "reason": None if started else (last_reason or "start_failed"),
                }
            )
        if not ack_items:
            return
        _call_with_worker_reregister(
            lambda: master.ack_dispatch(worker_id=worker_id, items=ack_items),
            register_worker,
        )
        accepted_count = sum(1 for item in ack_items if item.get("accepted"))
        if accepted_count > 0:
            state_payload = _build_state_payload()
            state_payload["current_task_count"] = len(running_tasks)
            master_ws_client.send_state_report(state_payload)

    def _handle_cancel_tasks(cancel_tasks: list[dict] | None) -> None:
        if not isinstance(cancel_tasks, list) or not cancel_tasks:
            return
        for item in cancel_tasks:
            task_id = str((item or {}).get("task_id", "")).strip()
            remote_task_id = str((item or {}).get("remote_task_id", "")).strip()
            if not task_id:
                continue
            if remote_task_id:
                try:
                    comfy.cancel_task(task_id=remote_task_id)
                    logger.info(
                        "cancel_task_sent",
                        extra={"event": "cancel_task_sent", "task_id": task_id, "remote_task_id": remote_task_id},
                    )
                except Exception as e:
                    logger.warning(
                        "cancel_task_failed",
                        extra={
                            "event": "cancel_task_failed",
                            "task_id": task_id,
                            "remote_task_id": remote_task_id,
                            "error": str(e),
                        },
                    )
            master.report(worker_id=worker_id, task_id=task_id, status="cancelled", progress=0)

    master_ws_client = _MasterWebSocketClient(
        base_url=settings.worker.MASTER_URL,
        worker_id=worker_id,
        token=settings.security.WORKER_TOKEN,
        dispatch_callback=_handle_dispatch,
        recover_callback=lambda data: _handle_recover_tasks(data.get("recover_tasks") if isinstance(data, dict) else None),
    )
    master_ws_client.start()

    def _send_initial_state() -> None:
        for _ in range(10):
            if master_ws_client.is_connected():
                state_payload = _build_state_payload()
                state_payload["current_task_count"] = len(running_tasks)
                master_ws_client.send_state_report(state_payload)
                _call_with_worker_reregister(
                    lambda: master.heartbeat(
                        worker_id=state_payload["worker_id"],
                        status=state_payload["status"],
                        gpus=state_payload["gpus"],
                        model_cache_items=state_payload["model_cache_items"],
                        pinned_bytes=state_payload["pinned_bytes"],
                        pinned_ratio=state_payload["pinned_ratio"],
                        cache_full=state_payload["cache_full"],
                        gpu_state_version=state_payload["gpu_state_version"],
                        gpu_state_timestamp=state_payload["gpu_state_timestamp"],
                        gpu_state_signature=state_payload["gpu_state_signature"],
                    ),
                    register_worker,
                )
                break
            time.sleep(0.5)

    threading.Thread(target=_send_initial_state, daemon=True).start()

    def loop_heartbeat() -> None:
        nonlocal last_state_signature
        state_report_interval = max(1, int(settings.api.WORKER_HEARTBEAT_INTERVAL_SEC))
        last_state_report_ts = 0.0
        while not stop.is_set():
            try:
                state_payload = _build_state_payload()
                state_payload["current_task_count"] = len(running_tasks)
                now_ts = time.time()
                state_signature = json.dumps(
                    state_payload,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                )
                if state_signature != last_state_signature or (now_ts - last_state_report_ts) >= state_report_interval:
                    if master_ws_client.send_state_report(state_payload):
                        last_state_report_ts = now_ts
                        last_state_signature = state_signature
                    else:
                        heartbeat_data = _call_with_worker_reregister(
                            lambda: master.heartbeat(
                                worker_id=state_payload["worker_id"],
                                status=state_payload["status"],
                                gpus=state_payload["gpus"],
                                model_cache_items=state_payload["model_cache_items"],
                                pinned_bytes=state_payload["pinned_bytes"],
                                pinned_ratio=state_payload["pinned_ratio"],
                                cache_full=state_payload["cache_full"],
                                gpu_state_version=state_payload["gpu_state_version"],
                                gpu_state_timestamp=state_payload["gpu_state_timestamp"],
                                gpu_state_signature=state_payload["gpu_state_signature"],
                            ),
                            register_worker,
                        )
                        dispatch = heartbeat_data.get("dispatch") if isinstance(heartbeat_data, dict) else None
                        _handle_dispatch(dispatch if isinstance(dispatch, dict) else None)
                        cancel_tasks = heartbeat_data.get("cancel_tasks") if isinstance(heartbeat_data, dict) else None
                        _handle_cancel_tasks(cancel_tasks)
                        _check_signature_change(heartbeat_data)
                        last_state_signature = state_signature
                        last_state_report_ts = now_ts
            except Exception:
                logger.debug("heartbeat cycle error (will retry)", exc_info=True)
            stop.wait(state_report_interval)

    def loop_gpu_state_monitor() -> None:
        interval = max(1, int(settings.worker.GPU_STATE_MONITOR_INTERVAL_SEC))
        verify_interval = max(2, int(settings.worker.GPU_STATE_VERIFY_INTERVAL_SEC))
        while not stop.is_set():
            try:
                _, changed = _refresh_gpu_state(force=False)
                if changed:
                    payload = _build_state_payload()
                    _push_gpu_state_if_due(payload, force=False)
                now_ts = time.time()
                should_verify = False
                with gpu_state_lock:
                    raw_last_verify_ts = gpu_state.get("last_verify_ts", 0.0)
                    last_verify_ts = (
                        float(raw_last_verify_ts) if isinstance(raw_last_verify_ts, (int, float, str)) else 0.0
                    )
                    if now_ts - last_verify_ts >= verify_interval:
                        gpu_state["last_verify_ts"] = now_ts
                        should_verify = True
                if should_verify:
                    sampled = _annotate_gpu_states(_collect_gpus())
                    sampled_signature = _gpu_signature(sampled)
                    with gpu_state_lock:
                        cached_signature = str(gpu_state.get("signature") or "")
                    if sampled_signature != cached_signature:
                        with gpu_state_lock:
                            raw_mismatch_total = gpu_state.get("mismatch_total", 0)
                            mismatch_total = (
                                int(raw_mismatch_total) if isinstance(raw_mismatch_total, (int, float, str)) else 0
                            )
                            raw_version = gpu_state.get("version", 0)
                            version = int(raw_version) if isinstance(raw_version, (int, float, str)) else 0
                            gpu_state["mismatch_total"] = mismatch_total + 1
                            gpu_state["version"] = version + 1
                            gpu_state["timestamp"] = isoformat_utc8(now_utc8())
                            gpu_state["signature"] = sampled_signature
                            gpu_state["gpus"] = sampled
                        payload = _build_state_payload()
                        _push_gpu_state_if_due(payload, force=True)
            except Exception:
                logger.debug("gpu_state_monitor cycle error (will retry)", exc_info=True)
            stop.wait(interval)

    def loop_preheat() -> None:
        interval = max(5, int(settings.api.WORKER_HEARTBEAT_INTERVAL_SEC))
        while not stop.is_set():
            try:
                plans = pull_preheat_plans(worker_id=worker_id, limit=max(1, settings.worker.WORKER_MAX_CONCURRENCY))
                for plan in plans:
                    if stop.is_set():
                        break
                    detail: str | None = None
                    success = True
                    task_key = f"preheat:{plan.plan_id}"
                    acquired: list[str] = []
                    try:
                        acquired = model_cache_runtime.prepare_for_task(
                            task_id=task_key,
                            workflow_json={"required_models": [plan.model_key]},
                        )
                        model_cache_runtime.evict_if_needed()
                    except Exception as exc:
                        success = False
                        detail = str(exc)
                    finally:
                        try:
                            model_cache_runtime.release_after_task(task_id=task_key, model_keys=acquired)
                            model_cache_runtime.evict_if_needed()
                        except Exception:
                            pass
                    report_preheat_result(plan_id=plan.plan_id, success=success, detail=detail)
            except Exception:
                logger.debug("preheat cycle error (will retry)", exc_info=True)
            stop.wait(interval)

    threading.Thread(target=loop_heartbeat, daemon=True).start()
    threading.Thread(target=loop_gpu_state_monitor, daemon=True).start()
    threading.Thread(target=loop_preheat, daemon=True).start()

    while True:
        time.sleep(3600)
