import os
import tempfile
from pathlib import PurePath

from fastapi import APIRouter, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from master.app.db.session import check_db_ready, check_migration_ready
from shared.config import get_settings
from shared.storage.factory import build_storage_gateway

router = APIRouter()


@router.get("/healthz")
def healthz():
    return JSONResponse({"status": "ok"})


@router.get("/readyz")
def readyz():
    settings = get_settings()
    try:
        check_db_ready()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"db_not_ready:{type(exc).__name__}") from exc
    if not check_migration_ready():
        raise HTTPException(status_code=503, detail="migration_not_ready")
    _ = settings.storage.STORAGE_MODE
    return JSONResponse({"status": "ready"})


def _sanitize_filename(filename: str) -> str:
    candidate = filename.strip()
    if not candidate:
        raise HTTPException(status_code=400, detail="invalid_filename")
    pure = PurePath(candidate)
    if pure.name != candidate or ".." in pure.parts:
        raise HTTPException(status_code=400, detail="invalid_filename")
    return candidate


@router.post("/internal/file/{task_id}/{filename}")
async def upload_file(task_id: str, filename: str, file: UploadFile = File(...), kind: str = Query(default="input")):
    if kind not in {"input", "output"}:
        raise HTTPException(status_code=400, detail="invalid_kind")
    safe_name = _sanitize_filename(filename)
    settings = get_settings()
    gateway = build_storage_gateway(settings)
    if kind == "input":
        stored = gateway.save_input(task_id, safe_name, file.file)
    else:
        with tempfile.NamedTemporaryFile(delete=False) as tmp:
            tmp.write(await file.read())
            temp_path = tmp.name
        try:
            stored = gateway.save_output(task_id, safe_name, temp_path)
        finally:
            os.unlink(temp_path)
    return JSONResponse(
        {
            "task_id": task_id,
            "filename": stored.filename,
            "storage_mode": stored.storage_mode,
            "size_bytes": stored.size_bytes,
            "sha256": stored.sha256,
        }
    )


@router.get("/internal/file/{task_id}/{filename}")
def download_file(task_id: str, filename: str, kind: str = Query(default="output")):
    if kind not in {"input", "output"}:
        raise HTTPException(status_code=400, detail="invalid_kind")
    safe_name = _sanitize_filename(filename)
    settings = get_settings()
    gateway = build_storage_gateway(settings)
    stream = gateway.open_stream(task_id, safe_name, kind=kind)
    return StreamingResponse(stream, media_type="application/octet-stream")
