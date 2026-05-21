import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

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


def execute_preheat(plan: PreheatPlan, model_cache_runtime) -> bool:
    settings = get_settings()
    
    if not model_cache_runtime.needs_cache():
        return False
    
    source_root = str(settings.worker.MODEL_CACHE_SOURCE_ROOT or "").strip()
    if not source_root:
        return False
    
    safe_key = plan.model_key.replace("\\", "/").strip().lstrip("/")
    safe_key = safe_key.replace("../", "").replace("..\\", "").replace(":", "__")
    
    if not safe_key or ".." in safe_key.split("/"):
        return False
    
    source_path = Path(source_root) / safe_key
    if not source_path.exists():
        return False
    
    dst = model_cache_runtime.cache_root / safe_key
    
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        import shutil
        shutil.copy2(source_path, dst)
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
