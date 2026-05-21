import json
import logging
import urllib.error
import urllib.request

from shared.config import get_settings
from shared.storage.directory_lock import DirectoryLockPayload

logger = logging.getLogger("worker.runtime")


def _get_comfy_base_url() -> str | None:
    settings = get_settings()
    return settings.worker.COMFY_WEBAPP_URL or None


def _fetch_input_lock_file() -> dict | None:
    base_url = _get_comfy_base_url()
    if not base_url:
        logger.warning("COMFY_WEBAPP_URL not configured")
        return None

    url = f"{base_url.rstrip('/')}/api/webapp/input/.master_input_lock.json"
    try:
        req = urllib.request.Request(url=url, method="GET")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            if resp.status >= 400:
                logger.warning(f"Failed to fetch input lock file: status={resp.status}")
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return data
    except urllib.error.HTTPError as e:
        logger.warning(f"Failed to fetch input lock file: HTTPError status={e.code}")
        return None
    except Exception as e:
        logger.warning(f"Failed to fetch input lock file: {type(e).__name__}: {e}")
        return None


def _fetch_model_lock_file() -> dict | None:
    base_url = _get_comfy_base_url()
    if not base_url:
        logger.warning("COMFY_WEBAPP_URL not configured")
        return None

    url = f"{base_url.rstrip('/')}/api/webapp/models/.master_model_lock.json"
    try:
        req = urllib.request.Request(url=url, method="GET")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            if resp.status >= 400:
                logger.warning(f"Failed to fetch model lock file: status={resp.status}")
                return None
            data = json.loads(resp.read().decode("utf-8"))
            return data
    except urllib.error.HTTPError as e:
        logger.warning(f"Failed to fetch model lock file: HTTPError status={e.code}")
        return None
    except Exception as e:
        logger.warning(f"Failed to fetch model lock file: {type(e).__name__}: {e}")
        return None


def verify_input_storage_shared(master_payload: dict | None) -> bool:
    if not master_payload:
        logger.warning("verify_input_storage_shared: master_payload is None")
        return False

    local_data = _fetch_input_lock_file()
    if not local_data:
        logger.warning("verify_input_storage_shared: failed to fetch local lock file")
        return False
    try:
        local_payload = DirectoryLockPayload.from_dict(local_data)
        master = DirectoryLockPayload.from_dict(master_payload)

        if local_payload.signature != master.signature:
            return False
        return True
    except Exception as e:
        logger.warning(f"Failed to verify input storage: {e}")
        return False


def verify_model_storage_shared(master_payload: dict | None) -> bool:
    if not master_payload:
        logger.warning("verify_model_storage_shared: master_payload is None")
        return False

    local_data = _fetch_model_lock_file()
    if not local_data:
        logger.warning("verify_model_storage_shared: failed to fetch local lock file")
        return False
    try:
        local_payload = DirectoryLockPayload.from_dict(local_data)
        master = DirectoryLockPayload.from_dict(master_payload)
        if local_payload.signature != master.signature:
            return False
        return True
    except Exception as e:
        logger.warning(f"Failed to verify model storage: {e}")
        return False


def get_local_input_signature() -> str | None:
    local_data = _fetch_input_lock_file()
    if not local_data:
        return None

    try:
        payload = DirectoryLockPayload.from_dict(local_data)
        return payload.signature
    except Exception as e:
        logger.warning(f"Failed to get local input signature: {e}")
        return None
