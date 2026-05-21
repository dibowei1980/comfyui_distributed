import base64
import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal, require_permission, require_user_principal
from master.app.core.errors import AppError
from master.app.core.responses import ok
from master.app.db.model_db import get_model_db
from master.app.db.session import SessionLocal, get_db
from master.app.models.entities import ModelHash, ModelOperationLog, ModelPath, ModelTypeDir
from master.app.services.model_metadata_service import MODEL_TYPE_KEYWORDS, ModelMetadataService
from shared.config import get_settings

router = APIRouter(prefix="/api/v1/models", tags=["models"])

UPLOAD_CHUNK_DIR = Path(tempfile.gettempdir()) / "model_uploads"


def log_operation(
    db: Session,
    model_name: str,
    operation: str,
    operator_id: str | None = None,
    operator_ip: str | None = None,
    detail: str | None = None,
):
    log = ModelOperationLog(
        model_name=model_name,
        operation=operation,
        operation_detail=detail,
        operator_id=operator_id,
        operator_ip=operator_ip,
    )
    db.add(log)
    db.commit()


def get_type_relative_dir(model_type: str) -> str:
    with SessionLocal() as session:
        type_row = session.execute(
            select(ModelTypeDir).where(ModelTypeDir.model_type == model_type)
        ).scalar_one_or_none()
        return type_row.relative_dir if type_row else model_type + "s"


def validate_model_type(model_type: str) -> bool:
    with SessionLocal() as session:
        type_row = session.execute(
            select(ModelTypeDir).where(ModelTypeDir.model_type == model_type)
        ).scalar_one_or_none()
        return type_row is not None


class RegisterModelRequest(BaseModel):
    model_name: str
    model_type: str
    file_hash: str
    source_path: str
    size_bytes: int
    relative_dir: str | None = None
    cover_image: str | None = None
    description: str | None = None
    tags: list[str] | None = None


class CreateTypeDirRequest(BaseModel):
    model_type: str
    relative_dir: str
    description: str | None = None


class UpdateTypeDirRequest(BaseModel):
    relative_dir: str | None = None
    description: str | None = None


class ScanModelsRequest(BaseModel):
    model_root: str | None = None
    model_type: str | None = None


class UpdateModelRequest(BaseModel):
    model_name: str | None = None
    model_type: str | None = None
    cover_image: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    status: str | None = None


class InitUploadRequest(BaseModel):
    filename: str
    file_size: int
    chunk_size: int = 5 * 1024 * 1024


class UploadChunkData(BaseModel):
    upload_id: str
    chunk_index: int
    chunk_hash: str


class CompleteUploadRequest(BaseModel):
    upload_id: str
    model_name: str
    model_type: str | None = None
    cover_image: str | None = None
    description: str | None = None
    tags: list[str] | None = None


@router.post("/scan")
async def scan_models(
    req: ScanModelsRequest | None = None,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    service = ModelMetadataService(db)
    result = service.scan_model_directory(
        model_root=req.model_root if req else None,
        model_type=req.model_type if req else None,
    )
    return ok(result)


class CreatePendingModelRequest(BaseModel):
    model_name: str
    model_type: str
    source_path: str
    size_bytes: int
    relative_dir: str


class BatchCreatePendingRequest(BaseModel):
    models: list[CreatePendingModelRequest]


@router.post("/create-pending")
async def create_pending_model(
    req: CreatePendingModelRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    service = ModelMetadataService(db)
    result = service.create_pending_model_from_scan(
        model_name=req.model_name,
        model_type=req.model_type,
        source_path=req.source_path,
        size_bytes=req.size_bytes,
        relative_dir=req.relative_dir,
    )
    return ok({
        "model_name": result.model_name,
        "model_type": result.model_type,
        "status": result.status,
    })


@router.post("/batch-create-pending")
async def batch_create_pending_models(
    req: BatchCreatePendingRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.responses import StreamingResponse
    
    models = req.models
    total = len(models)
    
    if total == 0:
        return ok({"success": 0, "failed": 0, "results": []})
    
    progress_state = {
        "current": 0,
        "total": total,
        "current_file": "",
        "current_file_progress": 0,
        "results": [],
        "completed": False,
    }
    lock = threading.Lock()
    
    def generate():
        service = ModelMetadataService(db)
        
        def update_progress(current, current_file, file_progress=0):
            with lock:
                progress_state["current"] = current
                progress_state["current_file"] = current_file
                progress_state["current_file_progress"] = file_progress
        
        def process_model(model_data):
            try:
                update_progress(
                    progress_state["current"] + 1,
                    model_data.model_name,
                    0
                )
                
                result = service.create_pending_model_from_scan(
                    model_name=model_data.model_name,
                    model_type=model_data.model_type,
                    source_path=model_data.source_path,
                    size_bytes=model_data.size_bytes,
                    relative_dir=model_data.relative_dir,
                )
                
                return {
                    "model_name": model_data.model_name,
                    "success": True,
                    "status": result.status,
                }
            except Exception as e:
                return {
                    "model_name": model_data.model_name,
                    "success": False,
                    "error": str(e),
                }
        
        yield f"data: {json.dumps({'type': 'start', 'total': total})}\n\n"
        
        max_workers = min(4, total)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = []
            for i, model_data in enumerate(models):
                future = executor.submit(process_model, model_data)
                futures.append((i, future))
            
            for i, future in futures:
                result = future.result()
                progress_state["results"].append(result)
                
                progress_data = {
                    "type": "progress",
                    "current": i + 1,
                    "total": total,
                    "current_file": models[i].model_name,
                    "success": result["success"],
                    "results": progress_state["results"],
                }
                yield f"data: {json.dumps(progress_data)}\n\n"
        
        success_count = sum(1 for r in progress_state["results"] if r["success"])
        failed_count = total - success_count
        
        final_data = {
            "type": "complete",
            "success": success_count,
            "failed": failed_count,
            "results": progress_state["results"],
        }
        yield f"data: {json.dumps(final_data)}\n\n"
    
    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )


@router.post("/register")
async def register_model(
    req: RegisterModelRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    service = ModelMetadataService(db)
    result = service.upsert_model_metadata(
        model_name=req.model_name,
        model_type=req.model_type,
        file_hash=req.file_hash,
        source_path=req.source_path,
        size_bytes=req.size_bytes,
        relative_dir=req.relative_dir,
        cover_image=req.cover_image,
        description=req.description,
        tags=req.tags,
        created_by=principal.user_id,
    )
    log_operation(
        db,
        model_name=req.model_name,
        operation="register",
        operator_id=principal.user_id,
        operator_ip=request.client.host if request.client else None,
        detail=f"Registered model of type {req.model_type}",
    )
    return ok(
        {
            "model_name": result.model_name,
            "model_type": result.model_type,
            "file_hash": result.file_hash,
            "relative_dir": result.relative_dir,
            "status": result.status,
            "cover_image": result.cover_image,
            "description": result.description,
            "tags": result.tags,
        }
    )


@router.get("/resolve")
def resolve_model(
    filename: str = Query(..., description="模型文件名"),
    db: Session = Depends(get_model_db),
):
    service = ModelMetadataService(db)
    model_key = service.resolve_model_key(filename)
    return ok({"model_key": model_key, "filename": filename})


@router.get("/types")
def list_model_types(
    db: Session = Depends(get_db),
    _: UserPrincipal = Depends(require_user_principal),
):
    rows = db.execute(select(ModelTypeDir).order_by(ModelTypeDir.id)).scalars().all()
    items = [
        {
            "model_type": row.model_type,
            "relative_dir": row.relative_dir,
            "description": row.description,
        }
        for row in rows
    ]
    return ok({"items": items})


@router.post("/types")
def create_type_dir(
    req: CreateTypeDirRequest,
    db: Session = Depends(get_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    existing = db.execute(
        select(ModelTypeDir).where(ModelTypeDir.model_type == req.model_type)
    ).scalar_one_or_none()
    if existing:
        raise AppError("TYPE_EXISTS", "Model type already exists", status_code=400)
    
    row = ModelTypeDir(
        model_type=req.model_type,
        relative_dir=req.relative_dir,
        description=req.description,
    )
    db.add(row)
    db.commit()
    return ok({
        "model_type": row.model_type,
        "relative_dir": row.relative_dir,
        "description": row.description,
    })


@router.put("/types/{model_type}")
def update_type_dir(
    model_type: str,
    req: UpdateTypeDirRequest,
    db: Session = Depends(get_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    row = db.execute(
        select(ModelTypeDir).where(ModelTypeDir.model_type == model_type)
    ).scalar_one_or_none()
    if row is None:
        raise AppError("TYPE_NOT_FOUND", "Model type not found", status_code=404)
    
    if req.relative_dir is not None:
        row.relative_dir = req.relative_dir
    if req.description is not None:
        row.description = req.description
    
    db.commit()
    return ok({
        "model_type": row.model_type,
        "relative_dir": row.relative_dir,
        "description": row.description,
    })


@router.delete("/types/{model_type}")
def delete_type_dir(
    model_type: str,
    db: Session = Depends(get_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    row = db.execute(
        select(ModelTypeDir).where(ModelTypeDir.model_type == model_type)
    ).scalar_one_or_none()
    if row is None:
        raise AppError("TYPE_NOT_FOUND", "Model type not found", status_code=404)
    
    db.delete(row)
    db.commit()
    return ok({"deleted": True})


@router.get("/list")
def list_models(
    model_type: str | None = Query(None, description="模型类型过滤"),
    status: str | None = Query(None, description="模型状态过滤"),
    search: str | None = Query(None, description="搜索关键词"),
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_model_db),
    _: UserPrincipal = Depends(require_user_principal),
):
    settings = get_settings()
    query = select(ModelHash)
    if model_type:
        query = query.where(ModelHash.model_type == model_type)
    if status:
        query = query.where(ModelHash.status == status)
    if search:
        query = query.where(ModelHash.model_name.ilike(f"%{search}%"))
    query = query.order_by(ModelHash.created_at.desc()).limit(limit).offset(offset)
    rows = db.execute(query).scalars().all()

    total_query = select(ModelHash)
    if model_type:
        total_query = total_query.where(ModelHash.model_type == model_type)
    if status:
        total_query = total_query.where(ModelHash.status == status)
    if search:
        total_query = total_query.where(ModelHash.model_name.ilike(f"%{search}%"))
    total = len(db.execute(total_query).scalars().all())

    items = []
    for row in rows:
        file_exists = False
        path_row = db.execute(
            select(ModelPath).where(ModelPath.file_hash == row.file_hash)
        ).scalar_one_or_none()
        if path_row and path_row.source_path:
            file_exists = Path(path_row.source_path).exists()
        items.append({
            "model_name": row.model_name,
            "model_type": row.model_type,
            "file_hash": row.file_hash,
            "relative_dir": row.relative_dir,
            "status": row.status,
            "file_exists": file_exists,
            "cover_image": row.cover_image,
            "description": row.description,
            "tags": row.tags,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        })
    return ok({"items": items, "total": total, "count": len(items)})


@router.get("/{model_name}")
def get_model(
    model_name: str,
    db: Session = Depends(get_model_db),
    _: UserPrincipal = Depends(require_user_principal),
):
    row = db.execute(
        select(ModelHash).where(ModelHash.model_name == model_name)
    ).scalar_one_or_none()
    if row is None:
        return ok(None)

    path_row = db.execute(
        select(ModelPath).where(ModelPath.file_hash == row.file_hash)
    ).scalar_one_or_none()

    settings = get_settings()
    relative_path = None
    if path_row and path_row.source_path:
        source_path = Path(path_row.source_path)
        cache_root = settings.storage.STORAGE_FILE_MODEL_ROOT
        if cache_root:
            cache_root_path = Path(cache_root)
            try:
                relative_path = str(source_path.relative_to(cache_root_path))
            except ValueError:
                relative_path = str(source_path)
        else:
            relative_path = str(source_path)

    return ok(
        {
            "model_name": row.model_name,
            "model_type": row.model_type,
            "file_hash": row.file_hash,
            "relative_dir": row.relative_dir,
            "relative_path": relative_path,
            "status": row.status,
            "cover_image": row.cover_image,
            "description": row.description,
            "tags": row.tags,
            "size_bytes": path_row.size_bytes if path_row else None,
            "source_path": path_row.source_path if path_row else None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }
    )


@router.put("/{model_name}")
def update_model(
    model_name: str,
    req: UpdateModelRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    row = db.execute(
        select(ModelHash).where(ModelHash.model_name == model_name)
    ).scalar_one_or_none()
    if row is None:
        raise AppError("MODEL_NOT_FOUND", "Model not found", status_code=404)

    changes = []
    if req.model_name is not None and req.model_name != model_name:
        existing = db.execute(
            select(ModelHash).where(ModelHash.model_name == req.model_name)
        ).scalar_one_or_none()
        if existing:
            raise AppError("MODEL_NAME_EXISTS", "Model name already exists", status_code=400)
        row.model_name = req.model_name
        changes.append(f"name: {model_name} -> {req.model_name}")

    if req.model_type is not None and req.model_type != row.model_type:
        if not validate_model_type(req.model_type):
            raise AppError("INVALID_MODEL_TYPE", "Invalid model type", status_code=400)
        
        new_relative_dir = get_type_relative_dir(req.model_type)
        
        path_row = db.execute(
            select(ModelPath).where(ModelPath.file_hash == row.file_hash)
        ).scalar_one_or_none()
        
        if path_row:
            settings = get_settings()
            model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
            if not model_root:
                model_root = str(Path.cwd() / "models")
            old_path = Path(path_row.source_path)
            new_dir = Path(model_root) / new_relative_dir
            new_path = new_dir / old_path.name
            
            if old_path.exists():
                new_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(old_path), str(new_path))
                path_row.source_path = str(new_path)
                changes.append(f"type: {row.model_type} -> {req.model_type}, moved to {new_relative_dir}")
            else:
                changes.append(f"type: {row.model_type} -> {req.model_type}")
        
        row.model_type = req.model_type
        row.relative_dir = new_relative_dir

    if req.cover_image is not None:
        row.cover_image = req.cover_image
        changes.append("cover_image")
    if req.description is not None:
        row.description = req.description
        changes.append("description")
    if req.tags is not None:
        row.tags = req.tags
        changes.append("tags")
    if req.status is not None:
        row.status = req.status
        changes.append(f"status: {req.status}")

    db.commit()
    log_operation(
        db,
        model_name=row.model_name,
        operation="update",
        operator_id=principal.user_id,
        operator_ip=request.client.host if request.client else None,
        detail=f"Updated: {', '.join(changes)}" if changes else "No changes",
    )
    return ok(
        {
            "model_name": row.model_name,
            "model_type": row.model_type,
            "status": row.status,
            "cover_image": row.cover_image,
            "description": row.description,
            "tags": row.tags,
        }
    )


@router.delete("/{model_name}")
def delete_model(
    model_name: str,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    try:
        service = ModelMetadataService(db)
        success = service.delete_model(model_name)
        if not success:
            raise AppError("MODEL_NOT_FOUND", f"Model '{model_name}' not found", status_code=404)

        log_operation(
            db,
            model_name=model_name,
            operation="delete",
            operator_id=principal.user_id,
            operator_ip=request.client.host if request.client else None,
            detail=f"Deleted model {model_name}",
        )
        return ok({"deleted": success})
    except AppError:
        raise
    except Exception as e:
        raise AppError("DELETE_ERROR", f"Failed to delete model: {str(e)}", status_code=500)


@router.post("/{model_name}/deactivate")
def deactivate_model(
    model_name: str,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    service = ModelMetadataService(db)
    success = service.deactivate_model(model_name)
    return ok({"deactivated": success})


@router.post("/upload/init")
def init_upload(
    req: InitUploadRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    try:
        UPLOAD_CHUNK_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise AppError("STORAGE_ERROR", f"Failed to create upload directory: {str(e)}", status_code=500)

    upload_id = hashlib.sha256(
        f"{req.filename}{req.file_size}{os.urandom(16).hex()}".encode()
    ).hexdigest()[:32]

    upload_dir = UPLOAD_CHUNK_DIR / upload_id
    try:
        upload_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise AppError("STORAGE_ERROR", f"Failed to create upload session directory: {str(e)}", status_code=500)

    manifest = {
        "filename": req.filename,
        "file_size": req.file_size,
        "chunk_size": req.chunk_size,
        "chunks": [],
        "user_id": principal.user_id,
    }
    try:
        with open(upload_dir / "manifest.json", "w") as f:
            json.dump(manifest, f)
    except OSError as e:
        raise AppError("FILE_WRITE_ERROR", f"Failed to create upload manifest: {str(e)}", status_code=500)

    total_chunks = (req.file_size + req.chunk_size - 1) // req.chunk_size
    return ok(
        {
            "upload_id": upload_id,
            "chunk_size": req.chunk_size,
            "total_chunks": total_chunks,
        }
    )


@router.post("/upload/chunk")
async def upload_chunk(
    upload_id: str = Form(...),
    chunk_index: int = Form(...),
    chunk: UploadFile = File(...),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    upload_dir = UPLOAD_CHUNK_DIR / upload_id
    if not upload_dir.exists():
        raise AppError("UPLOAD_SESSION_NOT_FOUND", "Upload session not found", status_code=404)

    try:
        manifest_path = upload_dir / "manifest.json"
        with open(manifest_path) as f:
            manifest = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        raise AppError("UPLOAD_MANIFEST_ERROR", f"Failed to read upload manifest: {str(e)}", status_code=500)

    chunk_path = upload_dir / f"chunk_{chunk_index}"
    chunk_hash = hashlib.sha256()

    try:
        with open(chunk_path, "wb") as f:
            content = await chunk.read()
            f.write(content)
            chunk_hash.update(content)
    except OSError as e:
        raise AppError("FILE_WRITE_ERROR", f"Failed to write chunk: {str(e)}", status_code=500)

    chunk_hash_str = chunk_hash.hexdigest()

    if chunk_index not in manifest["chunks"]:
        manifest["chunks"].append(chunk_index)
        with open(manifest_path, "w") as f:
            json.dump(manifest, f)

    return ok({"chunk_index": chunk_index, "chunk_hash": chunk_hash_str})


@router.get("/upload/status/{upload_id}")
def get_upload_status(
    upload_id: str,
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    upload_dir = UPLOAD_CHUNK_DIR / upload_id
    if not upload_dir.exists():
        return ok({"exists": False})

    manifest_path = upload_dir / "manifest.json"
    with open(manifest_path) as f:
        manifest = json.load(f)

    total_chunks = (manifest["file_size"] + manifest["chunk_size"] - 1) // manifest["chunk_size"]
    uploaded_chunks = sorted(manifest["chunks"])

    return ok(
        {
            "exists": True,
            "filename": manifest["filename"],
            "file_size": manifest["file_size"],
            "chunk_size": manifest["chunk_size"],
            "total_chunks": total_chunks,
            "uploaded_chunks": uploaded_chunks,
            "progress": len(uploaded_chunks) / total_chunks if total_chunks > 0 else 0,
        }
    )


@router.post("/upload/complete")
async def complete_upload(
    req: CompleteUploadRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    upload_dir = UPLOAD_CHUNK_DIR / req.upload_id
    if not upload_dir.exists():
        raise AppError("UPLOAD_SESSION_NOT_FOUND", "Upload session not found", status_code=404)

    try:
        manifest_path = upload_dir / "manifest.json"
        with open(manifest_path) as f:
            manifest = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        raise AppError("UPLOAD_MANIFEST_ERROR", f"Failed to read upload manifest: {str(e)}", status_code=500)

    total_chunks = (manifest["file_size"] + manifest["chunk_size"] - 1) // manifest["chunk_size"]
    if len(manifest["chunks"]) != total_chunks:
        raise AppError(
            "UPLOAD_INCOMPLETE",
            f"Missing chunks: {total_chunks - len(manifest['chunks'])} remaining",
            status_code=400,
        )

    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    if not model_root:
        model_root = str(Path.cwd() / "models")

    model_type = req.model_type
    if not model_type:
        filename_lower = manifest["filename"].lower()
        for mtype, keywords in MODEL_TYPE_KEYWORDS.items():
            if any(kw in filename_lower for kw in keywords):
                model_type = mtype
                break
        if not model_type:
            model_type = "checkpoint"

    relative_dir = get_type_relative_dir(model_type)

    target_dir = Path(model_root) / relative_dir
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise AppError("STORAGE_ERROR", f"Failed to create target directory: {str(e)}", status_code=500)

    target_path = target_dir / manifest["filename"]

    try:
        file_hash = hashlib.sha256()
        with open(target_path, "wb") as outfile:
            for i in range(total_chunks):
                chunk_path = upload_dir / f"chunk_{i}"
                with open(chunk_path, "rb") as chunk_file:
                    content = chunk_file.read()
                    outfile.write(content)
                    file_hash.update(content)
    except OSError as e:
        raise AppError("FILE_WRITE_ERROR", f"Failed to write model file: {str(e)}", status_code=500)

    file_hash_str = file_hash.hexdigest()
    size_bytes = manifest["file_size"]

    try:
        shutil.rmtree(upload_dir)
    except OSError:
        pass  # Cleanup failure is not critical

    model_name = req.model_name or manifest["filename"].rsplit(".", 1)[0]
    existing_model = db.execute(
        select(ModelHash).where(ModelHash.model_name == model_name)
    ).scalar_one_or_none()
    if existing_model:
        raise AppError("MODEL_NAME_EXISTS", f"模型名称 '{model_name}' 已存在，请使用其他名称", status_code=400)

    try:
        service = ModelMetadataService(db)
        result = service.upsert_model_metadata(
            model_name=model_name,
            model_type=model_type,
            file_hash=file_hash_str,
            source_path=str(target_path),
            size_bytes=size_bytes,
            relative_dir=relative_dir,
            cover_image=req.cover_image,
            description=req.description,
            tags=req.tags,
            created_by=principal.user_id,
        )
    except Exception as e:
        raise AppError("DATABASE_ERROR", f"Failed to save model metadata: {str(e)}", status_code=500)

    log_operation(
        db,
        model_name=result.model_name,
        operation="upload",
        operator_id=principal.user_id,
        operator_ip=request.client.host if request.client else None,
        detail=f"Uploaded {manifest['filename']} ({size_bytes} bytes) as {model_type}",
    )

    return ok(
        {
            "model_name": result.model_name,
            "model_type": result.model_type,
            "file_hash": result.file_hash,
            "relative_dir": result.relative_dir,
            "size_bytes": size_bytes,
            "cover_image": result.cover_image,
            "description": result.description,
            "tags": result.tags,
        }
    )


@router.post("/upload/cancel/{upload_id}")
def cancel_upload(
    upload_id: str,
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    upload_dir = UPLOAD_CHUNK_DIR / upload_id
    if upload_dir.exists():
        shutil.rmtree(upload_dir)
    return ok({"cancelled": True})


class CheckDuplicateRequest(BaseModel):
    filename: str
    model_type: str | None = None


@router.post("/upload/check-duplicate")
def check_duplicate(
    req: CheckDuplicateRequest,
    db: Session = Depends(get_model_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    if not model_root:
        model_root = str(Path.cwd() / "models")

    model_type = req.model_type
    if not model_type:
        filename_lower = req.filename.lower()
        for mtype, keywords in MODEL_TYPE_KEYWORDS.items():
            if any(kw in filename_lower for kw in keywords):
                model_type = mtype
                break
        if not model_type:
            model_type = "checkpoint"

    relative_dir = get_type_relative_dir(model_type)

    model_name = req.filename.rsplit(".", 1)[0] if "." in req.filename else req.filename
    
    existing = db.execute(
        select(ModelHash).where(ModelHash.model_name == model_name)
    ).scalar_one_or_none()

    return ok({
        "model_name": model_name,
        "model_type": model_type,
        "relative_dir": relative_dir,
        "exists": existing is not None,
        "existing_model": {
            "model_name": existing.model_name,
            "model_type": existing.model_type,
            "relative_dir": existing.relative_dir,
        } if existing else None,
    })


class CheckFileHashRequest(BaseModel):
    file_hash: str


@router.post("/upload/check-hash")
def check_file_hash(
    req: CheckFileHashRequest,
    db: Session = Depends(get_model_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    path_row = db.execute(
        select(ModelPath).where(ModelPath.file_hash == req.file_hash)
    ).scalar_one_or_none()
    
    if path_row is None:
        return ok({"exists": False, "model": None})
    
    model_row = db.execute(
        select(ModelHash).where(ModelHash.file_hash == req.file_hash)
    ).scalar_one_or_none()
    
    if model_row is None:
        return ok({"exists": False, "model": None})
    
    return ok({
        "exists": True,
        "model": {
            "model_name": model_row.model_name,
            "model_type": model_row.model_type,
            "relative_dir": model_row.relative_dir,
            "description": model_row.description,
            "tags": model_row.tags,
            "cover_image": model_row.cover_image,
            "status": model_row.status,
            "created_at": model_row.created_at.isoformat() if model_row.created_at else None,
            "size_bytes": path_row.size_bytes,
        }
    })


class ReplaceFileRequest(BaseModel):
    upload_id: str
    model_name: str


@router.post("/replace-file")
async def replace_model_file(
    req: ReplaceFileRequest,
    request: Request,
    db: Session = Depends(get_model_db),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    row = db.execute(
        select(ModelHash).where(ModelHash.model_name == req.model_name)
    ).scalar_one_or_none()
    if row is None:
        raise AppError("MODEL_NOT_FOUND", "Model not found", status_code=404)

    upload_dir = UPLOAD_CHUNK_DIR / req.upload_id
    if not upload_dir.exists():
        raise AppError("UPLOAD_SESSION_NOT_FOUND", "Upload session not found", status_code=404)

    try:
        manifest_path = upload_dir / "manifest.json"
        with open(manifest_path) as f:
            manifest = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError) as e:
        raise AppError("UPLOAD_MANIFEST_ERROR", f"Failed to read upload manifest: {str(e)}", status_code=500)

    total_chunks = (manifest["file_size"] + manifest["chunk_size"] - 1) // manifest["chunk_size"]
    if len(manifest["chunks"]) != total_chunks:
        raise AppError(
            "UPLOAD_INCOMPLETE",
            f"Missing chunks: {total_chunks - len(manifest['chunks'])} remaining",
            status_code=400,
        )

    settings = get_settings()
    model_root = settings.storage.STORAGE_FILE_MODEL_ROOT
    if not model_root:
        model_root = str(Path.cwd() / "models")

    relative_dir = get_type_relative_dir(row.model_type)

    target_dir = Path(model_root) / relative_dir
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise AppError("STORAGE_ERROR", f"Failed to create target directory: {str(e)}", status_code=500)

    target_path = target_dir / manifest["filename"]

    try:
        file_hash = hashlib.sha256()
        with open(target_path, "wb") as outfile:
            for i in range(total_chunks):
                chunk_path = upload_dir / f"chunk_{i}"
                with open(chunk_path, "rb") as chunk_file:
                    content = chunk_file.read()
                    outfile.write(content)
                    file_hash.update(content)
    except OSError as e:
        raise AppError("FILE_WRITE_ERROR", f"Failed to write model file: {str(e)}", status_code=500)

    file_hash_str = file_hash.hexdigest()
    size_bytes = manifest["file_size"]

    try:
        shutil.rmtree(upload_dir)
    except OSError:
        pass

    old_path_row = db.execute(
        select(ModelPath).where(ModelPath.file_hash == row.file_hash)
    ).scalar_one_or_none()

    row.file_hash = file_hash_str
    row.relative_dir = relative_dir

    path_row = db.execute(
        select(ModelPath).where(ModelPath.file_hash == file_hash_str)
    ).scalar_one_or_none()
    if path_row is None:
        path_row = ModelPath(
            file_hash=file_hash_str,
            source_path=str(target_path),
            size_bytes=size_bytes,
        )
        db.add(path_row)
    else:
        path_row.source_path = str(target_path)
        path_row.size_bytes = size_bytes

    db.commit()

    log_operation(
        db,
        model_name=row.model_name,
        operation="replace_file",
        operator_id=principal.user_id,
        operator_ip=request.client.host if request.client else None,
        detail=f"Replaced file with {manifest['filename']} ({size_bytes} bytes)",
    )

    return ok({
        "model_name": row.model_name,
        "model_type": row.model_type,
        "file_hash": file_hash_str,
        "relative_dir": relative_dir,
        "size_bytes": size_bytes,
    })


@router.post("/cover/upload")
async def upload_cover(
    cover: UploadFile = File(...),
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    if cover.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise AppError("INVALID_IMAGE_TYPE", "Only jpg, png, webp images are allowed", status_code=400)

    content = await cover.read()
    max_size = 2 * 1024 * 1024
    if len(content) > max_size:
        raise AppError("FILE_TOO_LARGE", f"Cover image must be less than 2MB, got {len(content) / 1024 / 1024:.2f}MB", status_code=400)

    mime_type = cover.content_type or "image/jpeg"
    base64_data = base64.b64encode(content).decode("utf-8")
    data_uri = f"data:{mime_type};base64,{base64_data}"

    return ok({"cover_id": None, "cover_path": data_uri})


@router.get("/logs")
def get_operation_logs(
    model_name: str | None = Query(None, description="模型名称过滤"),
    operation: str | None = Query(None, description="操作类型过滤"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_model_db),
    _: UserPrincipal = Depends(require_permission("comfy_master:create")),
):
    query = select(ModelOperationLog)
    if model_name:
        query = query.where(ModelOperationLog.model_name.ilike(f"%{model_name}%"))
    if operation:
        query = query.where(ModelOperationLog.operation == operation)
    query = query.order_by(ModelOperationLog.created_at.desc()).limit(limit).offset(offset)
    rows = db.execute(query).scalars().all()

    items = [
        {
            "id": row.id,
            "model_name": row.model_name,
            "operation": row.operation,
            "operation_detail": row.operation_detail,
            "operator_id": row.operator_id,
            "operator_ip": row.operator_ip,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]
    return ok({"items": items, "count": len(items)})
