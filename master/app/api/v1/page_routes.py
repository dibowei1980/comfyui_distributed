from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from master.app.core.auth import resolve_user_principal_from_request
from master.app.core.errors import AppError
from master.app.templates import render_template
from shared.config import get_settings

router = APIRouter(tags=["pages"])


@router.get("/webapp/login-page", response_class=HTMLResponse)
def webapp_login_page() -> HTMLResponse:
    settings = get_settings()
    html = render_template(
        "login.html",
        AUTH_MODE=settings.auth.AUTH_MODE,
        DEFAULT_REDIRECT_PATH=quote("/api/v1/webapp/manage-page", safe="/:?=&"),
    )
    return HTMLResponse(html)


@router.get("/webapp/tasks-page", response_class=HTMLResponse)
def webapp_tasks_page() -> RedirectResponse:
    return RedirectResponse(
        url="/api/v1/webapp/manage-page?panel=tasks",
        status_code=302,
    )


@router.get("/webapp/edit-page", response_class=HTMLResponse)
def webapp_edit_page() -> HTMLResponse:
    return HTMLResponse(
        content='<script>location.href = "/api/v1/webapp/manage-page";</script>',
        status_code=302,
    )


@router.get("/webapp/manage-page", response_class=HTMLResponse)
def webapp_manage_page(request: Request):
    try:
        resolve_user_principal_from_request(request=request)
    except AppError:
        return RedirectResponse(url="/api/v1/webapp/login-page", status_code=302)
    settings = get_settings()
    comfy_webapp_url = settings.worker.COMFY_WEBAPP_URL
    html = render_template(
        "manage.html",
        COMFY_WEBAPP_URL=comfy_webapp_url,
        AUTH_MODE=settings.auth.AUTH_MODE,
    )
    return HTMLResponse(html)


@router.get("/webapp/models-page", response_class=HTMLResponse)
def webapp_models_page(request: Request):
    try:
        resolve_user_principal_from_request(request=request)
    except AppError:
        return RedirectResponse(url="/api/v1/webapp/login-page", status_code=302)
    settings = get_settings()
    html = render_template(
        "models.html",
        AUTH_MODE=settings.auth.AUTH_MODE,
    )
    return HTMLResponse(html)


@router.get("/webapp/run-page", response_class=HTMLResponse)
def webapp_run_page() -> HTMLResponse:
    settings = get_settings()
    html = render_template("run.html", AUTH_MODE=settings.auth.AUTH_MODE)
    return HTMLResponse(html)


@router.get("/test-page", response_class=HTMLResponse)
def test_page() -> HTMLResponse:
    html = render_template("test.html")
    return HTMLResponse(html)


@router.get("/scheduler-ui", response_class=HTMLResponse)
def scheduler_ui() -> HTMLResponse:
    html = render_template("scheduler.html")
    return HTMLResponse(html)
