import logging

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal, require_permission, require_user_principal
from master.app.core.errors import AppError
from master.app.core.responses import ok
from master.app.db.session import get_db
from master.app.schemas.api_v1 import (
    BatchDeleteWebappsRequest,
    CreateWebappRequest,
    RebuildMappingRequest,
    UpdateWebappRequest,
    WebappTaskRequest,
)
from master.app.services.task_service import TaskService
from master.app.services.webapp_service import WebappService

_logger = logging.getLogger(__name__)

router = APIRouter(tags=["webapp-api"])


def _owner_scope(principal: UserPrincipal, scope: str) -> str | None:
    if scope == "all":
        return None
    return principal.user_id


def _manageable_owner_scope(principal: UserPrincipal) -> str | None:
    return None


def _has_any_permission(principal: UserPrincipal, permissions: tuple[str, ...]) -> bool:
    return any(principal.has_permission(item) for item in permissions)


_MANAGE_SCOPE_PERMISSIONS = ("comfy_master:create", "comfy_master:modify", "comfy_master:delete")


def _ensure_scope_permission(principal: UserPrincipal, scope: str) -> None:
    if scope == "published":
        if not principal.has_permission("comfy_master:execute"):
            raise AppError(code="AUTH_FORBIDDEN", message="scope published forbidden", status_code=403)
        return
    if scope not in {"mine", "all"}:
        raise AppError(code="VALIDATION_ERROR", message="scope invalid", status_code=400)
    if not _has_any_permission(principal, _MANAGE_SCOPE_PERMISSIONS):
        raise AppError(code="AUTH_FORBIDDEN", message="scope forbidden", status_code=403)
    if scope == "all" and not _has_any_permission(principal, _MANAGE_SCOPE_PERMISSIONS):
        raise AppError(code="AUTH_FORBIDDEN", message="scope all forbidden", status_code=403)


@router.get("/webapps")
def list_webapps(
    scope: str = Query(default="mine"),
    keyword: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    _ensure_scope_permission(principal, scope)
    if scope == "published":
        owner_user_id = None
        published_only = True
    else:
        owner_user_id = _owner_scope(principal, scope)
        published_only = False
    service = WebappService(db)
    data = service.list_webapps(
        owner_user_id=owner_user_id,
        keyword=keyword,
        page=page,
        page_size=page_size,
        published_only=published_only,
    )
    return ok(data)


@router.get("/webapp/{webapp_id}")
def get_webapp(
    webapp_id: str,
    scope: str = Query(default="mine"),
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    _ensure_scope_permission(principal, scope)
    if scope == "published":
        owner_user_id = None
        allow_published = True
    else:
        owner_user_id = _owner_scope(principal, scope)
        allow_published = False
    service = WebappService(db)
    data = service.get_webapp(
        webapp_id,
        owner_user_id=owner_user_id,
        allow_published=allow_published,
        selected_only=scope == "published",
    )
    if scope == "published" and not data.get("is_published"):
        raise AppError(code="RESOURCE_NOT_FOUND", message=f"webapp {webapp_id} not found", status_code=404)
    return ok(data)


@router.post("/webapp")
def create_webapp(
    payload: CreateWebappRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:create")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    return ok(
        service.create_webapp(
            name=payload.name,
            workflow_json=payload.workflow_json,
            created_by=payload.created_by or principal.user_id,
            owner_user_id=principal.user_id,
            owner_username=principal.username,
            webapp_id=payload.webapp_id,
            run_mode=payload.run_mode,
            tags=payload.tags,
        )
    )


@router.put("/webapp/{webapp_id}")
def update_webapp(
    webapp_id: str,
    payload: UpdateWebappRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:modify")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    if payload.workflow_json is not None:
        return ok(
            service.rebuild_mapping(
                webapp_id=webapp_id,
                workflow_json=payload.workflow_json,
                created_by=payload.created_by or principal.user_id,
                owner_user_id=_manageable_owner_scope(principal),
                actor_user_id=principal.user_id,
                owner_username=principal.username,
                name=payload.name,
                description=payload.description,
                run_mode=payload.run_mode,
                tags=payload.tags,
            )
        )
    return ok(
        service.update_webapp(
            webapp_id=webapp_id,
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
            name=payload.name,
            description=payload.description,
            run_mode=payload.run_mode,
            tags=payload.tags,
            node_info_list=(
                [item.model_dump() for item in payload.nodeInfoList] if payload.nodeInfoList is not None else None
            ),
        )
    )


@router.delete("/webapp/{webapp_id}")
def delete_webapp(
    webapp_id: str,
    principal: UserPrincipal = Depends(require_permission("comfy_master:delete")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    return ok(
        service.delete_webapps(
            webapp_ids=[webapp_id],
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
        )
    )


@router.post("/webapps/batch-delete")
def batch_delete_webapps(
    payload: BatchDeleteWebappsRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:delete")),
    db: Session = Depends(get_db),
):
    webapp_ids = [item.strip() for item in payload.webapp_ids if item and item.strip()]
    if not webapp_ids:
        raise AppError(code="VALIDATION_ERROR", message="webapp_ids invalid", status_code=400)
    service = WebappService(db)
    return ok(
        service.delete_webapps(
            webapp_ids=webapp_ids,
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
        )
    )


@router.post("/webapp/{webapp_id}/task")
def submit_webapp_task(
    webapp_id: str,
    payload: WebappTaskRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:execute")),
    db: Session = Depends(get_db),
):
    service = TaskService(db)
    task_id, replay, node_errors = service.submit_webapp_task(
        webapp_id=webapp_id,
        node_info_list=[item.model_dump() for item in payload.nodeInfoList],
        priority=payload.priority,
        client_request_id=payload.client_request_id,
        requester_user_id=principal.user_id,
        requester_username=principal.username,
        requester_permissions=list(principal.permissions),
    )
    data = {"task_id": str(task_id)}
    if node_errors:
        data["node_errors"] = node_errors
    return ok(data, message="idempotent replay" if replay else "ok")


@router.get("/task/{task_id}/outputs")
def get_outputs(
    task_id: int,
    principal: UserPrincipal = Depends(require_user_principal),
    db: Session = Depends(get_db),
):
    service = TaskService(db)
    payload = service.get_task(
        task_id,
        requester_user_id=principal.user_id,
        requester_permissions=list(principal.permissions),
    )
    outputs = payload.get("outputs") or []
    items = []
    for item in outputs:
        filename = item.get("filename")
        if filename:
            items.append({"filename": filename, "url": f"/api/v1/task/{task_id}/output/{filename}"})
    return ok({"task_id": str(task_id), "items": items})


@router.post("/webapp/{webapp_id}/rebuild-mapping")
def rebuild_mapping(
    webapp_id: str,
    payload: RebuildMappingRequest,
    principal: UserPrincipal = Depends(require_permission("comfy_master:modify")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    return ok(
        service.rebuild_mapping(
            webapp_id=webapp_id,
            workflow_json=payload.workflow_json,
            created_by=principal.user_id,
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
            owner_username=principal.username,
        )
    )


@router.post("/webapp/{webapp_id}/publish")
def publish_webapp(
    webapp_id: str,
    principal: UserPrincipal = Depends(require_permission("comfy_master:modify")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    return ok(
        service.publish_webapp(
            webapp_id=webapp_id,
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
            owner_username=principal.username,
            is_published=True,
        )
    )


@router.post("/webapp/{webapp_id}/unpublish")
def unpublish_webapp(
    webapp_id: str,
    principal: UserPrincipal = Depends(require_permission("comfy_master:modify")),
    db: Session = Depends(get_db),
):
    service = WebappService(db)
    return ok(
        service.publish_webapp(
            webapp_id=webapp_id,
            owner_user_id=_manageable_owner_scope(principal),
            actor_user_id=principal.user_id,
            owner_username=principal.username,
            is_published=False,
        )
    )
