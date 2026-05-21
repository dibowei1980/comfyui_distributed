import logging
import os
import uuid
from pathlib import Path

from shared.config import get_settings
from shared.storage.directory_lock import DirectoryLock, DirectoryLockPayload
from shared.timezone import isoformat_utc8, now_utc8

logger = logging.getLogger("master.input_storage_signature")

LOCK_FILE_NAME = ".master_input_lock.json"

_lock_instance: DirectoryLock | None = None


def get_master_id() -> str:
    settings = get_settings()
    configured = str(getattr(settings.app, "MASTER_ID", "") or os.environ.get("MASTER_ID", "") or "").strip()
    if configured:
        return configured
    return f"master-{uuid.uuid4().hex[:8]}"


def _get_input_directory() -> str | None:
    settings = get_settings()
    return settings.storage.STORAGE_FILE_INPUT_ROOT or None


def _get_lock_instance() -> DirectoryLock | None:
    global _lock_instance
    input_dir = _get_input_directory()
    if not input_dir:
        return None
    if _lock_instance is None:
        _lock_instance = DirectoryLock(directory=input_dir, lock_filename=LOCK_FILE_NAME, master_id=get_master_id())
    return _lock_instance


def build_input_storage_signature() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        return None
    master_id = get_master_id()
    input_dir = _get_input_directory()
    if not input_dir:
        return None
    normalized_root = str(Path(input_dir).resolve())
    signature = lock.compute_signature(normalized_root)
    return {
        "version": 1,
        "master_id": master_id,
        "input_root": input_dir,
        "input_root_realpath": normalized_root,
        "created_at": isoformat_utc8(now_utc8()),
        "signature": signature,
    }


def release_lock() -> None:
    global _lock_instance
    if _lock_instance is not None:
        _lock_instance.release()
        _lock_instance = None


def write_input_storage_lock() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        logger.warning("STORAGE_FILE_INPUT_ROOT not configured, skip writing input lock file")
        return None
    payload = lock.write(created_at=isoformat_utc8(now_utc8()))
    if payload is None:
        return None
    return payload.to_dict()


def read_input_storage_lock() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        return None
    payload = lock.read()
    if payload is None:
        return write_input_storage_lock()
    return payload.to_dict()


def verify_input_storage_shared(master_payload: dict) -> bool:
    lock = _get_lock_instance()
    if lock is None:
        return False
    try:
        payload = DirectoryLockPayload.from_dict(master_payload)
        return lock.verify_shared(payload)
    except Exception:
        return False
