import logging
import os
import uuid
from pathlib import Path

from shared.config import get_settings
from shared.storage.directory_lock import DirectoryLock, DirectoryLockPayload
from shared.timezone import isoformat_utc8, now_utc8

logger = logging.getLogger("master.model_storage_signature")

LOCK_FILE_NAME = ".master_model_lock.json"

_lock_instance: DirectoryLock | None = None


def get_master_id() -> str:
    settings = get_settings()
    configured = str(getattr(settings.app, "MASTER_ID", "") or os.environ.get("MASTER_ID", "") or "").strip()
    if configured:
        return configured
    return f"master-{uuid.uuid4().hex[:8]}"


def _get_lock_instance() -> DirectoryLock | None:
    global _lock_instance
    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    if not model_root:
        return None
    if _lock_instance is None:
        _lock_instance = DirectoryLock(directory=model_root, lock_filename=LOCK_FILE_NAME, master_id=get_master_id())
    return _lock_instance


def build_model_storage_signature() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        return None
    master_id = get_master_id()
    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    normalized_root = str(Path(model_root).resolve())
    signature = lock.compute_signature(normalized_root)
    return {
        "version": 1,
        "master_id": master_id,
        "storage_root": model_root,
        "storage_root_realpath": normalized_root,
        "created_at": isoformat_utc8(now_utc8()),
        "signature": signature,
    }


def release_lock() -> None:
    global _lock_instance
    if _lock_instance is not None:
        _lock_instance.release()
        _lock_instance = None


def write_model_storage_lock() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        logger.warning("STORAGE_FILE_MODEL_ROOT not configured, skip writing lock file")
        return None
    payload = lock.write(created_at=isoformat_utc8(now_utc8()))
    if payload is None:
        return None
    return payload.to_dict()


def read_model_storage_lock() -> dict | None:
    lock = _get_lock_instance()
    if lock is None:
        return None
    payload = lock.read()
    if payload is None:
        return write_model_storage_lock()
    return payload.to_dict()


def verify_model_storage_shared(master_payload: dict) -> bool:
    lock = _get_lock_instance()
    if lock is None:
        return False
    try:
        payload = DirectoryLockPayload.from_dict(master_payload)
        return lock.verify_shared(payload)
    except Exception:
        return False
