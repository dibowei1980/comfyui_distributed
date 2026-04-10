import hashlib
import uuid
from pathlib import PurePath

from fastapi import UploadFile

from master.app.core.errors import ValidationAppError
from shared.config import get_settings
from shared.storage.factory import build_storage_gateway


class ResourceService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.gateway = build_storage_gateway(self.settings)

    async def upload(self, upload_file: UploadFile) -> dict:
        filename = upload_file.filename or ""
        safe_name = PurePath(filename).name
        ext = PurePath(safe_name).suffix.lower()
        if ext not in self.settings.api.allowed_extensions():
            raise ValidationAppError("file extension not allowed")
        content = await upload_file.read()
        if len(content) > self.settings.api.UPLOAD_MAX_SIZE_MB * 1024 * 1024:
            raise ValidationAppError(f"file size exceeds limit {self.settings.api.UPLOAD_MAX_SIZE_MB}MB")
        new_name = f"{uuid.uuid4()}{ext}"
        stored = self.gateway.save_input(task_id="resource", filename=new_name, file_stream=_BytesReader(content))
        return {
            "fileName": stored.filename,
            "fileType": "IMAGE",
            "sizeBytes": stored.size_bytes,
            "sha256": hashlib.sha256(content).hexdigest(),
        }


class _BytesReader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.offset = 0

    def read(self, size: int = -1) -> bytes:
        if size == -1:
            size = len(self.data) - self.offset
        if self.offset >= len(self.data):
            return b""
        end = min(len(self.data), self.offset + size)
        chunk = self.data[self.offset : end]
        self.offset = end
        return chunk
