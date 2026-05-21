import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from shared.config import get_settings
from shared.logging.context import bind_request_id

_excluded_paths: set[str] | None = None


def _get_excluded_paths() -> set[str]:
    global _excluded_paths
    if _excluded_paths is None:
        _excluded_paths = get_settings().app.excluded_paths()
    return _excluded_paths


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        # start_ts = time.time()
        request_id = request.headers.get("X-Request-Id") or str(uuid.uuid4())
        bind_request_id(request_id)
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        # excluded = _get_excluded_paths()
        # if request.url.path not in excluded:
            # cost_ms = int((time.time() - start_ts) * 1000)
            # request.app.logger.info(
            #     f"{request.method} {request.url.path} {response.status_code} {cost_ms}ms",
            #     extra={"event": "http_access"},
            # )
        return response
