from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy.orm import Session

from master.app.core.auth import require_worker_token
from master.app.core.responses import ok
from master.app.db.session import get_db
from master.app.schemas.internal_v1 import (
    WorkerDispatchAckRequest,
    WorkerGpuStatePushRequest,
    WorkerHeartbeatRequest,
    WorkerPollRequest,
    WorkerRegisterRequest,
    WorkerStateReportRequest,
    WorkerTaskReportRequest,
)
from master.app.services.worker_service import WorkerService

router = APIRouter(prefix="/internal/v1/worker", tags=["worker"], dependencies=[Depends(require_worker_token)])


@router.post("/register")
def register_worker(
    payload: WorkerRegisterRequest,
    token: str = Depends(require_worker_token),
    db: Session = Depends(get_db),
):
    service = WorkerService(db)
    return ok(
        service.register(
            worker_id=payload.worker_id,
            hostname=payload.hostname,
            ip=payload.ip,
            max_concurrency=payload.max_concurrency,
            gpus=[item.model_dump() for item in payload.gpus],
            token=token,
            input_delivery_mode=payload.input_delivery_mode,
            model_delivery_mode=payload.model_delivery_mode,
        )
    )


@router.post("/heartbeat")
def heartbeat(payload: WorkerHeartbeatRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    gpus = [item.model_dump() for item in payload.gpus] if payload.gpus is not None else None
    model_cache_items = (
        [item.model_dump() for item in payload.model_cache_items] if payload.model_cache_items is not None else None
    )
    return ok(
        service.heartbeat(
            worker_id=payload.worker_id,
            status=payload.status,
            pinned_bytes=payload.pinned_bytes,
            pinned_ratio=payload.pinned_ratio,
            cache_full=payload.cache_full,
            gpus=gpus,
            model_cache_items=model_cache_items,
            gpu_state_version=payload.gpu_state_version,
            gpu_state_timestamp=payload.gpu_state_timestamp,
            gpu_state_signature=payload.gpu_state_signature,
        )
    )


@router.post("/state/report")
def report_state(payload: WorkerStateReportRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(
        service.report_state(
            worker_id=payload.worker_id,
            status=payload.status,
            pinned_bytes=payload.pinned_bytes,
            pinned_ratio=payload.pinned_ratio,
            cache_full=payload.cache_full,
            gpus=[item.model_dump() for item in payload.gpus],
            model_cache_items=[item.model_dump() for item in payload.model_cache_items],
            gpu_state_version=payload.gpu_state_version,
            gpu_state_timestamp=payload.gpu_state_timestamp,
            gpu_state_signature=payload.gpu_state_signature,
        )
    )


@router.post("/gpu-state/push")
def push_gpu_state(payload: WorkerGpuStatePushRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(
        service.push_gpu_state(
            worker_id=payload.worker_id,
            status=payload.status,
            pinned_bytes=payload.pinned_bytes,
            pinned_ratio=payload.pinned_ratio,
            cache_full=payload.cache_full,
            gpus=[item.model_dump() for item in payload.gpus],
            model_cache_items=[item.model_dump() for item in payload.model_cache_items],
            gpu_state_version=payload.gpu_state_version,
            gpu_state_timestamp=payload.gpu_state_timestamp,
            gpu_state_signature=payload.gpu_state_signature,
        )
    )


@router.get("/gpu-sync/metrics")
def gpu_sync_metrics(db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(service.gpu_sync_metrics())


@router.post("/poll")
def poll(payload: WorkerPollRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(service.poll(payload.worker_id))


@router.post("/task/ack")
def ack(payload: WorkerDispatchAckRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(
        service.ack_dispatch(
            worker_id=payload.worker_id,
            items=[item.model_dump() for item in payload.items],
        )
    )


@router.post("/task/{task_id}/report")
def report(task_id: int, payload: WorkerTaskReportRequest, db: Session = Depends(get_db)):
    service = WorkerService(db)
    return ok(
        service.report(
            worker_id=payload.worker_id,
            task_id=task_id,
            status=payload.status,
            outputs=payload.outputs,
            error_code=payload.error_code,
            error_message=payload.error_message,
            node_errors=payload.node_errors,
            progress=payload.progress,
            remote_task_id=payload.remote_task_id,
        )
    )


@router.post("/task/{task_id}/output/upload")
def upload_output(
    task_id: int,
    filename: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    service = WorkerService(db)
    return ok(service.upload_output(task_id=task_id, filename=filename, file=file))
