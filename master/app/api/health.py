import io
from pathlib import Path, PurePath

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from master.app.core.auth import require_worker_token
from master.app.db.session import check_db_ready, check_migration_ready
from shared.config import get_settings
from shared.storage.factory import build_storage_gateway

router = APIRouter()


@router.get("/healthz")
def healthz():
    return JSONResponse({"status": "ok"})


@router.get("/readyz")
def readyz():
    try:
        check_db_ready()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"db_not_ready:{type(exc).__name__}") from exc
    if not check_migration_ready():
        raise HTTPException(status_code=503, detail="migration_not_ready")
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
        stored = gateway.save_output(task_id, safe_name, io.BytesIO(await file.read()))
    return JSONResponse(
        {
            "task_id": task_id,
            "filename": stored.filename,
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


def _sanitize_model_relative_path(relative_path: str) -> str:
    relative_path = relative_path.strip().replace("\\", "/").lstrip("/")
    if not relative_path:
        raise HTTPException(status_code=400, detail="invalid_model_path")
    if ".." in relative_path.split("/"):
        raise HTTPException(status_code=400, detail="invalid_model_path")
    return relative_path


@router.get("/internal/model/{relative_path:path}")
def download_model(relative_path: str, _: str = Depends(require_worker_token)):
    safe_relative = _sanitize_model_relative_path(relative_path)
    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    if not model_root:
        raise HTTPException(status_code=500, detail="model_root_not_configured")
    
    model_path = Path(model_root) / safe_relative
    if not model_path.exists() or not model_path.is_file():
        raise HTTPException(status_code=404, detail="model_not_found")
    
    try:
        model_path.resolve().relative_to(Path(model_root).resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid_model_path")
    
    def file_iterator():
        with model_path.open("rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                yield chunk
    
    return StreamingResponse(
        file_iterator(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{model_path.name}"'}
    )
