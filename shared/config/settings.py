from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    APP_NAME: str = "comfyui-distributed"
    APP_ENV: Literal["local", "dev", "staging", "prod"] = "local"
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARN", "ERROR"] = "INFO"
    TIMEZONE: str = "Asia/Shanghai"
    LOG_ACCESS_EXCLUDE_PATHS: str = Field(
        default="/internal/v1/worker/heartbeat,/internal/v1/worker/gpu-state/push",
        description="Comma-separated paths to exclude from access logs",
    )

    def excluded_paths(self) -> set[str]:
        values = [item.strip() for item in self.LOG_ACCESS_EXCLUDE_PATHS.split(",")]
        return {item for item in values if item}


class HttpSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    HOST: str = "0.0.0.0"
    PORT: int = Field(default=8000, ge=1, le=65535)
    WORKERS: int = Field(default=1, ge=1, le=16)
    READ_TIMEOUT_SEC: int = Field(default=60, ge=1, le=600)


class DbSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    DB_DSN: str = "postgresql://comfy:comfy_pwd@localhost:5432/comfy_cluster"
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=100)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=200)
    DB_POOL_RECYCLE_SEC: int = Field(default=1800, ge=30, le=86400)
    TASK_ARCHIVE_RETENTION_DAYS: int = Field(default=15, ge=1, le=3650)
    TASK_ARCHIVE_BATCH_SIZE: int = Field(default=500, ge=100, le=5000)
    TASK_ARCHIVE_INTERVAL_MIN: int = Field(default=60, ge=10, le=1440)
    TASK_ARCHIVE_PURGE_DAYS: int = Field(default=90, ge=30, le=3650)
    TASK_ARCHIVE_PURGE_BATCH_SIZE: int = Field(default=1000, ge=100, le=10000)

    @model_validator(mode="after")
    def validate_dsn(self) -> "DbSettings":
        if not (
            self.DB_DSN.startswith("postgresql://")
            or self.DB_DSN.startswith("postgresql+psycopg://")
            or self.DB_DSN.startswith("sqlite://")
        ):
            raise ValueError("DB_DSN 仅支持 postgresql:// 或 postgresql+psycopg:// 或 sqlite://")
        if self.DB_DSN.startswith("sqlite:///") and not self.DB_DSN.startswith("sqlite:////"):
            sqlite_path = self.DB_DSN.removeprefix("sqlite:///")
            if sqlite_path and sqlite_path != ":memory:" and not Path(sqlite_path).is_absolute():
                project_root = Path(__file__).resolve().parents[2]
                self.DB_DSN = f"sqlite:///{(project_root / sqlite_path).resolve().as_posix()}"
        return self


class SecuritySettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    WORKER_TOKEN: str = ""
    INTERNAL_API_KEY: str = ""


class AuthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    AUTH_MODE: Literal["header_stub", "sso"] = "header_stub"
    AUTH_ALLOW_HEADER_FALLBACK: bool = True
    AUTH_COOKIE_NAME: str = "COMFY_MASTER_SESSION"
    AUTH_COOKIE_DOMAIN: str = ""
    AUTH_COOKIE_PATH: str = "/"
    AUTH_COOKIE_SECURE: bool = False
    AUTH_COOKIE_SAMESITE: Literal["lax", "strict", "none"] = "lax"
    AUTH_COOKIE_MAX_AGE_SEC: int = Field(default=28800, ge=300, le=604800)
    AUTH_STUB_PASSWORD: str = Field(default="comfy_master")
    AUTH_SESSION_SECRET: str = ""
    AUTH_REDIRECT_PATH: str = "/api/v1/webapp/manage-page"
    AUTH_TEMP_COOKIE_NAME: str = "COMFY_MASTER_SSO_STATE"
    AUTH_TEMP_COOKIE_MAX_AGE_SEC: int = Field(default=600, ge=60, le=3600)
    AUTH_SUPER_ADMIN_ROLES: str = "ROLE_SUPER_ADMIN,superadmin,admin"
    AUTH_CACHE_TTL_SEC: int = Field(default=300, ge=0, le=3600)
    AUTH_HTTP_TIMEOUT_SEC: int = Field(default=10, ge=1, le=60)
    SSO_BASE_URL: str = Field(default="http://localhost:8080")
    SSO_BROWSER_URL: str = Field(default="")
    SSO_CLIENT_ID: str = Field(default="comfy_master")
    SSO_CLIENT_SECRET: str = Field(default="")
    SSO_AUTH_URL_PATH: str = Field(default="/api/sso/auth-url")
    SSO_LOGIN_PATH: str = Field(default="/sso/login")
    SSO_TOKEN_PATH: str = Field(default="/api/sso/token")
    SSO_SESSION_PATH: str = Field(default="/api/sso/session")
    SSO_API_TOKEN_VALIDATE_PATH: str = Field(default="/api/sso/api-token/validate")
    SSO_REGISTER_CLIENT_PATH: str = Field(default="/api/sso/register-client")
    SSO_LOGOUT_PATH: str = Field(default="/sso/logout")
    SSO_LOGOUT_CALLBACK_URL: str = Field(default="http://localhost:8000/api/v1/auth/sso/logout-callback")


class WorkerRuntimeSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env_worker", env_file_encoding="utf-8", extra="ignore")
    MASTER_URL: str = "http://localhost:8000"
    WORKER_ID: str = "worker-local-1"
    WORKER_MAX_CONCURRENCY: int = Field(default=1, ge=1, le=16)
    WORKER_HOSTNAME: str = ""
    WORKER_IP: str = ""
    COMFY_WEBAPP_URL: str = "http://localhost:8188"
    COMFY_WEBAPP_API_KEY: str = ""
    DELETE_INPUT_FILES_AFTER_TASK: bool = True
    WEBAPP_RUN_RETRY_TIMES: int = Field(default=2, ge=0, le=10)
    WEBAPP_STATUS_POLL_INTERVAL_SEC: int = Field(default=1, ge=1, le=60)
    WEBAPP_RUN_TIMEOUT_SEC: int = Field(default=1800, ge=30, le=86400)
    OUTPUT_DOWNLOAD_RETRY_TIMES: int = Field(default=3, ge=0, le=10)
    MODEL_CACHE_ROOT: str = ""
    MODEL_CACHE_SOURCE_ROOT: str = ""
    MODEL_CACHE_MAX_GB: float = Field(default=20.0, ge=1.0, le=10000.0)
    MODEL_CACHE_HIGH_WATERMARK: float = Field(default=0.85, gt=0.0, le=1.0)
    MODEL_CACHE_LOW_WATERMARK: float = Field(default=0.7, gt=0.0, le=1.0)
    MODEL_CACHE_DEFAULT_TTL_SEC: int = Field(default=86400, ge=60, le=604800)
    MODEL_DOWNLOAD_MAX_RETRY: int = Field(default=2, ge=0, le=10)
    GPU_STATE_MONITOR_INTERVAL_SEC: int = Field(default=1, ge=1, le=30)
    GPU_STATE_PUSH_DEBOUNCE_MS: int = Field(default=200, ge=0, le=5000)
    GPU_STATE_VERIFY_INTERVAL_SEC: int = Field(default=10, ge=2, le=300)
    DISPATCH_START_RETRY_BASE_MS: int = Field(default=100, ge=10, le=5000)
    DISPATCH_START_MAX_RETRY: int = Field(default=3, ge=1, le=10)
    DISPATCH_FALLBACK_POLL_INTERVAL_SEC: int = Field(default=5, ge=1, le=30)
    
    @property
    def MODEL_CACHE_MAX_BYTES(self) -> int:
        return int(self.MODEL_CACHE_MAX_GB * 1024 * 1024 * 1024)


class StorageSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    STORAGE_FILE_MODEL_ROOT: str = ""
    STORAGE_FILE_INPUT_ROOT: str = ""
    STORAGE_FILE_OUTPUT_ROOT: str = ""
    MASTER_PROXY_UPLOAD_MAX_MB: int = Field(default=100, ge=1, le=20480)
    DOWNLOAD_LOCK_TTL_SEC: int = Field(default=1800, ge=60, le=172800)
    PREHEAT_ANALYSIS_WINDOW_MIN: int = Field(default=30, ge=5, le=60)

    @property
    def MODEL_DB_DSN(self) -> str:
        if self.STORAGE_FILE_MODEL_ROOT:
            model_dir = Path(self.STORAGE_FILE_MODEL_ROOT)
            model_dir.mkdir(parents=True, exist_ok=True)
            db_path = model_dir / ".model_metadata.db"
            return f"sqlite:///{db_path}"
        return "sqlite:///:memory:"

    @model_validator(mode="after")
    def validate_storage_settings(self) -> "StorageSettings":
        if self.MASTER_PROXY_UPLOAD_MAX_MB <= 0:
            raise ValueError("MASTER_PROXY_UPLOAD_MAX_MB 必须大于 0")
        return self


class SchedulingSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    VRAM_ESTIMATE_MODE: Literal["static", "history", "user_override", "hybrid"] = "hybrid"
    VRAM_ESTIMATE_HEADROOM_RATIO: float = Field(default=0.1, ge=0.05, le=0.3)
    CACHE_AFFINITY_WEIGHT: float = Field(default=0.5, ge=0.0, le=1.0)
    CACHE_STATE_STALE_SEC: int = Field(default=120, ge=10, le=86400)
    WEBAPP_HEAT_ALPHA: float = Field(default=0.2, ge=0.0, le=10.0)
    WEBAPP_HEAT_DECAY_FACTOR: float = Field(default=0.98, gt=0.0, le=1.0)
    WEBAPP_HEAT_MIN_SCORE: float = Field(default=0.01, ge=0.0, le=10.0)
    GPU_MEMORY_INSUFFICIENT_THRESHOLD_GB: float = Field(default=2.0, ge=0.0, le=256.0)
    GPU_NORMAL_UTILIZATION_PERCENT: int = Field(default=30, ge=0, le=100)
    GPU_NORMAL_SUSTAINED_SEC: int = Field(default=10, ge=1, le=3600)
    GPU_STATE_STALE_SEC: int = Field(default=300, ge=10, le=3600)
    GPU_OVERLOAD_MEMORY_USAGE_PERCENT: float = Field(default=10.0, ge=0.0, le=100.0)
    GPU_OVERLOAD_UTILIZATION_PERCENT: int = Field(default=30, ge=0, le=100)
    GPU_OVERLOAD_SUSTAINED_SEC: int = Field(default=30, ge=1, le=3600)
    SCHEDULING_LOG_ENABLED: bool = True


class ApiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
    UPLOAD_ALLOWED_EXTENSIONS: str = ".png,.jpg,.jpeg,.webp"
    UPLOAD_MAX_SIZE_MB: int = Field(default=20, ge=1, le=2048)
    UPLOAD_RENAME_STRATEGY: Literal["uuid"] = "uuid"
    MAPPING_STRICT_MODE: bool = False
    WORKER_HEARTBEAT_INTERVAL_SEC: int = Field(default=5, ge=2, le=60)
    WORKER_HEARTBEAT_TIMEOUT_SEC: int = Field(default=30, ge=10, le=300)
    HEARTBEAT_DB_WRITE_INTERVAL: int = Field(default=6, ge=1, le=60)
    RECOVERY_SCAN_INTERVAL_SEC: int = Field(default=5, ge=1, le=60)
    ASSIGNED_EXPIRE_SEC: int = Field(default=15, ge=5, le=120)
    TASK_EXEC_TIMEOUT_SEC: int = Field(default=1800, ge=60, le=86400)
    CANCEL_GRACE_SEC: int = Field(default=30, ge=5, le=300)
    REQUEUE_BATCH_SIZE: int = Field(default=200, ge=10, le=2000)
    HEARTBEAT_TIMEOUT_CONSECUTIVE_N: int = Field(default=2, ge=1, le=10)
    CACHE_PINNED_ALERT_RATIO: float = Field(default=0.8, ge=0.0, le=1.0)
    CACHE_PINNED_ALERT_BYTES: int = Field(default=0, ge=0)
    GPU_SYNC_EVENT_QUEUE_SIZE: int = Field(default=2048, ge=64, le=200000)
    GPU_SYNC_WORKER_THREADS: int = Field(default=1, ge=1, le=8)
    GPU_SYNC_STALE_TOLERANCE_SEC: int = Field(default=120, ge=1, le=3600)
    GPU_SYNC_CONFIRM_MAX_AGE_SEC: int = Field(default=5, ge=1, le=120)
    DISPATCH_BATCH_SIZE: int = Field(default=8, ge=1, le=256)
    DISPATCH_ACK_TIMEOUT_SEC: int = Field(default=5, ge=1, le=120)
    DISPATCH_PUSH_MAX_RETRY: int = Field(default=3, ge=1, le=10)
    SCHEDULER_SCAN_INTERVAL_SEC: int = Field(default=15, ge=5, le=30)
    SCHEDULER_STALL_ALERT_SEC: int = Field(default=60, ge=30, le=3600)

    def allowed_extensions(self) -> set[str]:
        values = [item.strip().lower() for item in self.UPLOAD_ALLOWED_EXTENSIONS.split(",")]
        return {value if value.startswith(".") else f".{value}" for value in values if value}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app: AppSettings = AppSettings()
    http: HttpSettings = HttpSettings()
    db: DbSettings = DbSettings()
    security: SecuritySettings = SecuritySettings()
    auth: AuthSettings = AuthSettings()
    worker: WorkerRuntimeSettings = WorkerRuntimeSettings()
    storage: StorageSettings = StorageSettings()
    scheduling: SchedulingSettings = SchedulingSettings()
    api: ApiSettings = ApiSettings()

    @model_validator(mode="after")
    def validate_cross_settings(self) -> "Settings":
        if self.app.APP_ENV == "prod" and not self.security.WORKER_TOKEN:
            raise ValueError("生产环境必须配置 WORKER_TOKEN")
        if self.auth.AUTH_MODE == "sso" and not self.auth.SSO_BASE_URL:
            raise ValueError("AUTH_MODE=sso 时必须配置 SSO_BASE_URL")
        if self.auth.AUTH_MODE == "sso" and not self.auth.AUTH_SESSION_SECRET:
            raise ValueError("AUTH_MODE=sso 时必须配置 AUTH_SESSION_SECRET")
        if self.api.TASK_EXEC_TIMEOUT_SEC <= self.api.ASSIGNED_EXPIRE_SEC:
            raise ValueError("TASK_EXEC_TIMEOUT_SEC 必须大于 ASSIGNED_EXPIRE_SEC")
        if self.api.ASSIGNED_EXPIRE_SEC >= self.api.WORKER_HEARTBEAT_TIMEOUT_SEC:
            raise ValueError("ASSIGNED_EXPIRE_SEC 必须小于 WORKER_HEARTBEAT_TIMEOUT_SEC")
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
