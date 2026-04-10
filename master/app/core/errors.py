from dataclasses import dataclass

from fastapi import HTTPException


@dataclass
class AppError(Exception):
    code: str
    message: str
    status_code: int = 400
    node_errors: dict | None = None


class ValidationAppError(AppError):
    def __init__(self, message: str, node_errors: dict | None = None) -> None:
        super().__init__(code="VALIDATION_ERROR", message=message, status_code=400, node_errors=node_errors)


def as_http_exception(err: AppError) -> HTTPException:
    detail = {"code": err.code, "message": err.message}
    if err.node_errors:
        detail["node_errors"] = err.node_errors
    return HTTPException(status_code=err.status_code, detail=detail)
