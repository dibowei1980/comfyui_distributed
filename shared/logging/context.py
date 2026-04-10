from contextvars import ContextVar

request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
task_id_ctx: ContextVar[str | None] = ContextVar("task_id", default=None)
worker_id_ctx: ContextVar[str | None] = ContextVar("worker_id", default=None)


def bind_request_id(request_id: str | None) -> None:
    request_id_ctx.set(request_id)


def bind_task_id(task_id: str | None) -> None:
    task_id_ctx.set(task_id)


def bind_worker_id(worker_id: str | None) -> None:
    worker_id_ctx.set(worker_id)


def get_log_context() -> dict[str, str | None]:
    return {
        "request_id": request_id_ctx.get(),
        "task_id": task_id_ctx.get(),
        "worker_id": worker_id_ctx.get(),
    }
