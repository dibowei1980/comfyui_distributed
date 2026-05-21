from fastapi.responses import JSONResponse

from shared.logging.context import get_log_context


def request_id_value() -> str:
    return get_log_context().get("request_id") or ""


def ok(data: dict | list | None = None, message: str = "ok") -> JSONResponse:
    payload = {"code": "OK", "message": message, "request_id": request_id_value(), "data": data if data is not None else {}}
    return JSONResponse(payload)


def err(code: str, message: str, status_code: int, node_errors: dict | None = None) -> JSONResponse:
    payload = {"code": code, "message": message, "request_id": request_id_value()}
    if node_errors:
        payload["node_errors"] = node_errors
    return JSONResponse(payload, status_code=status_code)
