import json
import urllib.error
import urllib.request
from datetime import datetime

from master.app.schemas.preheat_plan import PreheatPlan
from shared.config import get_settings
from shared.timezone import ensure_utc8, now_utc8


def pull_preheat_plans(worker_id: str, limit: int) -> list[PreheatPlan]:
    settings = get_settings()
    url = settings.worker.MASTER_URL.rstrip("/") + "/internal/v1/preheat/pull"
    payload = {"worker_id": worker_id, "limit": max(1, int(limit))}
    req = urllib.request.Request(url=url, method="POST", data=json.dumps(payload).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    if settings.security.WORKER_TOKEN:
        req.add_header("x-worker-token", settings.security.WORKER_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=settings.http.READ_TIMEOUT_SEC) as resp:
            raw = resp.read()
    except Exception:
        return []
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return []
    rows = data.get("data", data)
    if not isinstance(rows, list):
        return []
    plans: list[PreheatPlan] = []
    now = now_utc8()
    for item in rows:
        if not isinstance(item, dict):
            continue
        plan_id = str(item.get("plan_id", "")).strip()
        model_key = str(item.get("model_key", "")).strip()
        if not plan_id or not model_key:
            continue
        expire_raw = item.get("expire_at")
        expire_at = now
        if isinstance(expire_raw, str) and expire_raw.strip():
            text = expire_raw.strip().replace("Z", "+00:00")
            try:
                expire_at = datetime.fromisoformat(text)
            except Exception:
                expire_at = now
        expire_at = ensure_utc8(expire_at) or now
        plans.append(
            PreheatPlan(
                plan_id=plan_id,
                model_key=model_key,
                priority=int(item.get("priority", 0) or 0),
                target_selector=item.get("target_selector") if isinstance(item.get("target_selector"), dict) else {},
                expire_at=expire_at,
                reason=str(item.get("reason", "")).strip(),
            )
        )
    return plans


def execute_preheat(plan: PreheatPlan) -> bool:
    settings = get_settings()
    cache_root = settings.worker.MODEL_CACHE_ROOT.strip() or settings.storage.STORAGE_SHARED_ROOT
    source_root = settings.worker.MODEL_CACHE_SOURCE_ROOT.strip() or settings.storage.STORAGE_SHARED_ROOT
    if not cache_root or not source_root:
        return False
    safe_key = plan.model_key.replace("\\", "/").strip().lstrip("/")
    safe_key = safe_key.replace("../", "").replace("..\\", "").replace(":", "__")
    src = source_root.rstrip("/\\") + "\\" + safe_key.replace("/", "\\")
    dst = cache_root.rstrip("/\\") + "\\" + safe_key.replace("/", "\\")
    req = urllib.request.Request(url="file:///" + src.replace("\\", "/"), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=settings.http.READ_TIMEOUT_SEC) as rf:
            data = rf.read()
    except Exception:
        return False
    try:
        import os

        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as wf:
            wf.write(data)
    except Exception:
        return False
    return True


def report_preheat_result(plan_id: str, success: bool, detail: str | None) -> None:
    settings = get_settings()
    url = settings.worker.MASTER_URL.rstrip("/") + "/internal/v1/preheat/report"
    payload = {"plan_id": plan_id, "success": bool(success), "detail": detail}
    req = urllib.request.Request(url=url, method="POST", data=json.dumps(payload).encode("utf-8"))
    req.add_header("Content-Type", "application/json")
    if settings.security.WORKER_TOKEN:
        req.add_header("x-worker-token", settings.security.WORKER_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=settings.http.READ_TIMEOUT_SEC):
            return
    except urllib.error.URLError:
        return
