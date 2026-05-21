import logging

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from master.app.core.auth import UserPrincipal
from master.app.core.errors import AppError
from master.app.db.session import get_db
from master.app.services.api_token_service import ApiTokenService
from master.app.services.resource_service import ResourceService
from master.app.services.task_service import TaskService
from master.app.services.webapp_service import WebappService

logger = logging.getLogger("master.openapi")

router = APIRouter()


def _resolve_api_key_principal(apiKey: str, db: Session) -> UserPrincipal:
    if not apiKey or not apiKey.strip():
        raise AppError(code="AUTH_FAILED", message="apiKey is required", status_code=401)
    service = ApiTokenService(db)
    return service.resolve_api_key(apiKey.strip())


class OpenApiRunRequest(BaseModel):
    webappId: str
    apiKey: str
    nodeInfoList: list[dict] = Field(default_factory=list)


class OpenApiStatusRequest(BaseModel):
    apiKey: str
    taskId: str


class OpenApiOutputsRequest(BaseModel):
    apiKey: str
    taskId: str


class OpenApiCancelRequest(BaseModel):
    apiKey: str
    taskId: str


@router.get("/api/webapp/apiCallDemo")
def get_node_info(
    apiKey: str = Query(...),
    webappId: str = Query(...),
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(apiKey, db)
    service = WebappService(db)
    data = service.get_webapp(
        webappId,
        owner_user_id=principal.user_id,
        allow_published=True,
    )
    node_info_list = data.get("nodeInfoList") or []
    return {"data": {"nodeInfoList": node_info_list}}


@router.post("/task/openapi/upload")
async def upload_file(
    apiKey: str = Form(...),
    fileType: str = Form(default="input"),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    _resolve_api_key_principal(apiKey, db)
    service = ResourceService()
    data = await service.upload(file)
    return {"msg": "success", "data": {"fileName": data["fileName"]}}


@router.post("/task/openapi/ai-app/run")
def submit_task(
    payload: OpenApiRunRequest,
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(payload.apiKey, db)
    service = TaskService(db)
    task_id, replay, node_errors = service.submit_webapp_task(
        webapp_id=payload.webappId,
        node_info_list=payload.nodeInfoList,
        priority=0,
        client_request_id=None,
        requester_user_id=principal.user_id,
        requester_username=principal.username,
        requester_permissions=list(principal.permissions),
    )
    if node_errors:
        logger.warning(f"node errors in openapi submit: {node_errors}")
    return {"code": 0, "data": {"taskId": str(task_id)}}


@router.post("/task/openapi/status")
def query_task_status(
    payload: OpenApiStatusRequest,
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(payload.apiKey, db)
    service = TaskService(db)
    try:
        data = service.get_task(
            int(payload.taskId),
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    except (ValueError, AppError) as exc:
        if isinstance(exc, AppError) and exc.code == "TASK_NOT_FOUND":
            return {"code": 1, "msg": "APIKEY_TASK_NOT_FOUND"}
        return {"code": 1, "msg": str(exc)}
    return {
        "code": 0,
        "data": {
            "taskId": data["task_id"],
            "status": data["status"],
            "progress": data.get("progress"),
        },
    }


@router.post("/task/openapi/outputs")
def query_task_outputs(
    payload: OpenApiOutputsRequest,
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(payload.apiKey, db)
    service = TaskService(db)
    try:
        data = service.get_task(
            int(payload.taskId),
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    except (ValueError, AppError) as exc:
        if isinstance(exc, AppError) and exc.code == "TASK_NOT_FOUND":
            return {"code": 1, "msg": "APIKEY_TASK_NOT_FOUND"}
        return {"code": 1, "msg": str(exc)}
    status = data.get("status", "")
    if status in ("completed",):
        outputs = data.get("outputs") or []
        file_urls = []
        for item in outputs:
            filename = item.get("filename")
            if filename:
                file_urls.append({"fileUrl": f"/task/openapi/output/{payload.taskId}/{filename}"})
        if file_urls:
            return {"code": 0, "data": file_urls}
        return {"code": 0, "data": []}
    if status in ("failed", "cancelled"):
        return {"code": 805, "data": {"failedReason": data.get("failedReason") or status}}
    return {"code": 1, "data": {"status": status}}


@router.get("/task/openapi/output/{task_id}/{filename}")
def download_output(
    task_id: int,
    filename: str,
    apiKey: str = Query(...),
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(apiKey, db)
    service = TaskService(db)
    stream = service.get_output_stream(
        task_id=task_id,
        filename=filename,
        requester_user_id=principal.user_id,
        requester_permissions=list(principal.permissions),
    )
    return StreamingResponse(stream, media_type="application/octet-stream")


@router.post("/task/openapi/cancel")
def cancel_task(
    payload: OpenApiCancelRequest,
    db: Session = Depends(get_db),
):
    principal = _resolve_api_key_principal(payload.apiKey, db)
    service = TaskService(db)
    try:
        result = service.cancel_task(
            int(payload.taskId),
            requester_user_id=principal.user_id,
            requester_permissions=list(principal.permissions),
        )
    except (ValueError, AppError) as exc:
        if isinstance(exc, AppError) and exc.code == "TASK_NOT_FOUND":
            return {"code": 1, "msg": "APIKEY_TASK_NOT_FOUND"}
        return {"code": 1, "msg": str(exc)}
    return {"code": 0, "data": {"taskId": result["task_id"], "status": result["status"]}}
