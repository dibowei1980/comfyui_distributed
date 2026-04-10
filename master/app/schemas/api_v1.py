from pydantic import BaseModel, Field


class InputFileItem(BaseModel):
    nodeId: str
    fieldName: str | None = None
    fileName: str


class SubmitTaskRequest(BaseModel):
    client_request_id: str | None = None
    priority: int = 0
    workflow_json: dict
    webapp_id: str | None = None
    input_files: list[InputFileItem] | None = None


class NodeInfoItem(BaseModel):
    nodeId: str
    nodeName: str | None = None
    fieldName: str
    fieldType: str
    fieldValue: str | int | float | bool | None = None
    fieldData: list[str] | None = None
    displayName: str | None = None
    description: str | None = None
    required: bool | None = None
    editable: bool | None = None
    fileContent: str | None = None
    originalFilename: str | None = None


class WebappTaskRequest(BaseModel):
    client_request_id: str | None = None
    priority: int = 0
    nodeInfoList: list[NodeInfoItem] = Field(default_factory=list)


class RebuildMappingRequest(BaseModel):
    workflow_json: dict
    created_by: str | None = None


class CreateWebappRequest(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    workflow_json: dict
    tags: list[str] | None = Field(default_factory=list)
    created_by: str | None = None
    webapp_id: str | None = None
    run_mode: str | None = Field(default="8g", pattern=r"^(8g|16g|24g|32g|48g)$")


class UpdateWebappRequest(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    workflow_json: dict | None = None
    tags: list[str] | None = None
    created_by: str | None = None
    run_mode: str | None = Field(default=None, pattern=r"^(8g|16g|24g|32g|48g)$")
    nodeInfoList: list[NodeInfoItem] | None = None


class BatchDeleteWebappsRequest(BaseModel):
    webapp_ids: list[str] = Field(min_length=1, max_length=200)


class BatchDeleteTasksRequest(BaseModel):
    task_ids: list[int] = Field(min_length=1, max_length=200)


class UserLoginRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    username: str | None = Field(default=None, max_length=128)
    password: str = Field(min_length=1, max_length=256)
    user_role: str | None = Field(default="user", max_length=32)
    user_token: str | None = None
    roles: list[str] = Field(default_factory=list)
    permissions: list[str] = Field(default_factory=list)
