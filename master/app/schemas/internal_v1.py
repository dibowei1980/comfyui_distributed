from pydantic import BaseModel, Field


class WorkerGPUItem(BaseModel):
    gpu_index: int
    gpu_name: str
    gpu_core_count: int | None = Field(default=None, ge=0)
    total_memory_mb: int
    used_memory_mb: int = 0
    utilization_percent: int = 0
    temperature_c: int | None = None
    process_count: int = Field(default=0, ge=0)
    processes: list[dict] = Field(default_factory=list)
    comfyui_running: bool = False
    comfy_queue_task_count: int = Field(default=0, ge=0)
    normal_since: str | None = None
    overload_since: str | None = None
    is_normal: bool = False
    is_overloaded: bool = False


class WorkerModelCacheItem(BaseModel):
    model_key: str
    status: str
    ref_count: int = Field(default=0, ge=0)
    pin: bool = False
    size_bytes: int | None = Field(default=None, ge=0)
    last_access_at: str | None = None
    source: str | None = None


class WorkerRegisterRequest(BaseModel):
    worker_id: str
    hostname: str
    ip: str
    max_concurrency: int = Field(default=1, ge=1, le=16)
    gpus: list[WorkerGPUItem] = Field(default_factory=list)
    input_delivery_mode: str | None = None
    model_delivery_mode: str | None = None


class WorkerHeartbeatRequest(BaseModel):
    worker_id: str
    status: str | None = None
    pinned_bytes: int = Field(default=0, ge=0)
    pinned_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    cache_full: bool = False
    gpu_state_version: int = Field(default=0, ge=0)
    gpu_state_timestamp: str | None = None
    gpu_state_signature: str | None = None
    gpus: list[WorkerGPUItem] | None = None
    model_cache_items: list[WorkerModelCacheItem] | None = None


class WorkerStateReportRequest(BaseModel):
    worker_id: str
    status: str
    pinned_bytes: int = Field(default=0, ge=0)
    pinned_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    cache_full: bool = False
    gpu_state_version: int = Field(default=0, ge=0)
    gpu_state_timestamp: str | None = None
    gpu_state_signature: str | None = None
    gpus: list[WorkerGPUItem] = Field(default_factory=list)
    model_cache_items: list[WorkerModelCacheItem] = Field(default_factory=list)


class WorkerGpuStatePushRequest(BaseModel):
    worker_id: str
    status: str
    gpu_state_version: int = Field(default=0, ge=0)
    gpu_state_timestamp: str
    gpu_state_signature: str | None = None
    gpus: list[WorkerGPUItem] = Field(default_factory=list)
    model_cache_items: list[WorkerModelCacheItem] = Field(default_factory=list)
    pinned_bytes: int = Field(default=0, ge=0)
    pinned_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    cache_full: bool = False


class WorkerPollRequest(BaseModel):
    worker_id: str


class WorkerTaskReportRequest(BaseModel):
    worker_id: str
    status: str
    outputs: list[dict] | None = None
    error_code: str | None = None
    error_message: str | None = None
    node_errors: dict | None = None
    progress: int | None = None
    remote_task_id: str | None = None


class WorkerDispatchAckItem(BaseModel):
    task_id: int = Field(ge=1)
    accepted: bool = True
    eta_sec: int | None = Field(default=None, ge=0, le=3600)
    reason: str | None = None


class WorkerDispatchAckRequest(BaseModel):
    worker_id: str
    items: list[WorkerDispatchAckItem] = Field(default_factory=list)


class PreheatPullRequest(BaseModel):
    worker_id: str
    limit: int = Field(default=1, ge=1, le=100)


class PreheatReportRequest(BaseModel):
    plan_id: str
    success: bool
    detail: str | None = None
