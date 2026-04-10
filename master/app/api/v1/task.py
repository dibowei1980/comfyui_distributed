from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal, resolve_user_principal_from_request
from master.app.core.errors import AppError
from master.app.core.responses import ok
from master.app.db.session import get_db
from master.app.schemas.api_v1 import BatchDeleteTasksRequest, SubmitTaskRequest
from master.app.services.task_service import TaskService
from shared.config import get_settings

router = APIRouter(prefix="/api/v1", tags=["task"])


def _resolve_task_actor(
    request: Request,
    authorization: str = Header(default=""),
    x_worker_token: str = Header(default=""),
    x_user_id: str = Header(default=""),
    x_user_name: str = Header(default=""),
    x_user_role: str = Header(default="user"),
    x_user_token: str = Header(default=""),
    x_user_roles: str = Header(default=""),
    x_user_permissions: str = Header(default=""),
) -> tuple[UserPrincipal | None, bool]:
    settings = get_settings()
    expected_worker_token = str(settings.security.WORKER_TOKEN or "").strip()
    if expected_worker_token and x_worker_token and x_worker_token == expected_worker_token:
        return None, True
    principal = resolve_user_principal_from_request(
        request=request,
        authorization=authorization,
        x_user_id=x_user_id,
        x_user_name=x_user_name,
        x_user_role=x_user_role,
        x_user_token=x_user_token,
        x_user_roles=x_user_roles,
        x_user_permissions=x_user_permissions,
    )
    return principal, False


def _require_user_principal(actor: tuple[UserPrincipal | None, bool]) -> UserPrincipal:
    principal, is_worker = actor
    if is_worker or principal is None:
        raise AppError(code="AUTH_FAILED", message="authentication required", status_code=401)
    return principal


@router.post("/task")
def submit_task(payload: SubmitTaskRequest, db: Session = Depends(get_db)):
    service = TaskService(db)
    task_id, replay = service.submit_task(
        workflow_json=payload.workflow_json,
        webapp_id=payload.webapp_id,
        webapp_node_info=None,
        input_files=[item.model_dump() for item in payload.input_files] if payload.input_files else None,
        priority=payload.priority,
        client_request_id=payload.client_request_id,
    )
    return ok({"task_id": str(task_id)}, message="idempotent replay" if replay else "ok")


@router.get("/task/{task_id}")
def get_task(
    task_id: int,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal, is_worker = actor
    requester_user_id = None if is_worker or principal is None else principal.user_id
    requester_permissions = list(principal.permissions) if principal is not None else None
    service = TaskService(db)
    return ok(
        service.get_task(
            task_id,
            requester_user_id=requester_user_id,
            requester_permissions=requester_permissions,
        )
    )


@router.post("/task/{task_id}/cancel")
def cancel_task(
    task_id: int,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    return ok(
        service.cancel_task(
            task_id,
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    )


@router.delete("/task/{task_id}")
def delete_task(
    task_id: int,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    return ok(
        service.delete_task(
            task_id,
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    )


@router.get("/task/{task_id}/output/{filename}")
def output_file(
    task_id: int,
    filename: str,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    stream = service.get_output_stream(
        task_id=task_id,
        filename=filename,
        requester_user_id=principal.user_id,
        requester_permissions=list(principal.permissions),
    )
    return StreamingResponse(stream, media_type="application/octet-stream")


@router.get("/tasks")
def list_tasks(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    status: str | None = Query(default=None),
    since_days: int | None = Query(default=None, ge=1, le=365),
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    return ok(
        service.list_tasks(
            page=page,
            page_size=page_size,
            status=status,
            since_days=since_days,
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    )


@router.post("/tasks/batch-delete")
def batch_delete_tasks(
    payload: BatchDeleteTasksRequest,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    return ok(
        service.batch_delete_tasks(
            payload.task_ids,
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    )


@router.post("/tasks/batch-download")
def batch_download_outputs(
    payload: BatchDeleteTasksRequest,
    actor: tuple[UserPrincipal | None, bool] = Depends(_resolve_task_actor),
    db: Session = Depends(get_db),
):
    principal = _require_user_principal(actor)
    service = TaskService(db)
    zip_buffer = service.batch_download_outputs(
        payload.task_ids,
        requester_user_id=principal.user_id,
        requester_permissions=list(principal.permissions),
    )
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=tasks_outputs.zip"},
    )
