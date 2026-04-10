from fastapi import APIRouter, File, UploadFile

from master.app.core.responses import ok
from master.app.services.resource_service import ResourceService

router = APIRouter(prefix="/api/v1", tags=["resource"])


@router.post("/resource/upload")
async def upload_resource(file: UploadFile = File(...)):
    service = ResourceService()
    data = await service.upload(file)
    return ok(data)
