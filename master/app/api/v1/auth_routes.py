import hashlib
import hmac
import logging
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse

from master.app.core.auth import (
    UserPrincipal,
    authenticate_user_principal,
    clear_session_cookie,
    require_user_principal,
    write_session_cookie,
)
from master.app.core.auth_session import decode_session, encode_session
from master.app.core.errors import AppError
from master.app.core.responses import ok
from master.app.schemas.api_v1 import UserLoginRequest
from master.app.services.external_auth import ExternalAuthService
from shared.config import get_settings

_logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])


def _first_non_empty(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v is not None and v != "":
            return v
    return None


def _extract_data(response: dict) -> dict:
    return response.get("data", response) if isinstance(response, dict) else {}


def _normalize_redirect_path(redirect_path: str | None) -> str:
    if not redirect_path:
        return "/api/v1/webapp/manage-page"
    if redirect_path.startswith("http://") or redirect_path.startswith("https://"):
        return redirect_path
    if not redirect_path.startswith("/"):
        return "/" + redirect_path
    return redirect_path


def _merge_query_params(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    for key, value in params.items():
        if value is not None and value != "":
            query[key] = value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _force_sso_reauth_url(auth_url: str, force_login: bool) -> str:
    if not force_login:
        return auth_url
    return _merge_query_params(auth_url, {"prompt": "login", "max_age": "0"})


def _to_absolute_url(request: Request, target: str) -> str:
    if target.startswith("http://") or target.startswith("https://"):
        return target
    base = str(request.base_url).rstrip("/")
    path = target if target.startswith("/") else f"/{target}"
    return f"{base}{path}"


def _build_sso_logout_url(request: Request, return_to: str) -> str:
    settings = get_settings()
    sso_browser_url = settings.auth.SSO_BROWSER_URL or settings.auth.SSO_BASE_URL
    logout_base = f"{sso_browser_url.rstrip('/')}/{settings.auth.SSO_LOGOUT_PATH.lstrip('/')}"
    callback = _to_absolute_url(request, return_to)
    return _merge_query_params(
        logout_base,
        {
            "client_id": settings.auth.SSO_CLIENT_ID,
            "post_logout_redirect_uri": callback,
            "redirect_uri": callback,
            "returnUrl": callback,
            "service": callback,
        },
    )


def _merge_user_payloads(token_payload: dict, user_payload: dict, session_user: dict) -> dict:
    merged = {}
    for src in [token_payload, user_payload, session_user]:
        if isinstance(src, dict):
            for k, v in src.items():
                if v is not None and v != "" and k not in merged:
                    merged[k] = v
    return merged


def _resolve_user_role(user: dict) -> str:
    roles = user.get("roles") or []
    permissions = user.get("permissions") or user.get("authorities") or []
    if isinstance(roles, str):
        roles = [r.strip() for r in roles.split(",") if r.strip()]
    if isinstance(permissions, str):
        permissions = [p.strip() for p in permissions.split(",") if p.strip()]
    if "admin" in roles or "ADMIN" in roles:
        return "admin"
    if any(p.startswith("comfy_master:") for p in permissions):
        return "user"
    return "user"


def _auth_payload(principal: UserPrincipal) -> dict:
    return {
        "user_id": principal.user_id,
        "username": principal.username,
        "user_role": principal.user_role,
        "permissions": list(principal.permissions),
        "roles": list(principal.roles),
    }


def _write_sso_temp_cookie(response, temp_session: dict):
    settings = get_settings()
    encoded = encode_session(temp_session)
    response.set_cookie(
        key=settings.auth.AUTH_TEMP_COOKIE_NAME,
        value=encoded,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=600,
        path=settings.auth.AUTH_COOKIE_PATH,
        domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
    )


def _clear_sso_temp_cookie(response):
    settings = get_settings()
    response.set_cookie(
        key=settings.auth.AUTH_TEMP_COOKIE_NAME,
        value="",
        max_age=0,
        expires=0,
        httponly=True,
        secure=True,
        samesite="lax",
        path=settings.auth.AUTH_COOKIE_PATH,
        domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
    )
    response.delete_cookie(
        settings.auth.AUTH_TEMP_COOKIE_NAME,
        path=settings.auth.AUTH_COOKIE_PATH,
        domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _clear_identity_cookies(response, request: Request) -> None:
    settings = get_settings()
    cookie_names = {
        settings.auth.AUTH_COOKIE_NAME,
        settings.auth.AUTH_TEMP_COOKIE_NAME,
        "sessionId",
        "sessionid",
        "SESSION",
        "JSESSIONID",
        "token",
        "TOKEN",
        "rememberMe",
        "remember_me",
        "remember",
        "auth_token",
        "access_token",
        "refresh_token",
    }
    for raw_name in request.cookies.keys():
        normalized = str(raw_name or "")
        lowered = normalized.lower()
        if any(key in lowered for key in ("session", "token", "remember", "auth")):
            cookie_names.add(normalized)
    for cookie_name in cookie_names:
        response.set_cookie(
            key=cookie_name,
            value="",
            max_age=0,
            expires=0,
            httponly=True,
            secure=True,
            samesite="lax",
            path=settings.auth.AUTH_COOKIE_PATH,
            domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
        )
        response.delete_cookie(
            cookie_name,
            path=settings.auth.AUTH_COOKIE_PATH,
            domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
            secure=True,
            httponly=True,
            samesite="lax",
        )


@router.get("/auth/sso/login")
def auth_sso_login(
    request: Request,
    redirect_path: str | None = Query(default=None),
    force_login: bool = Query(default=False),
) -> RedirectResponse:
    settings = get_settings()
    if settings.auth.AUTH_MODE != "sso":
        return RedirectResponse(url=_normalize_redirect_path(redirect_path), status_code=302)
    callback_url = str(request.url_for("auth_sso_callback"))
    auth_service = ExternalAuthService()
    auth_data = _extract_data(auth_service.get_auth_url(redirect_uri=callback_url))
    auth_url = _first_non_empty(auth_data, "auth_url", "authUrl", "url")
    sso_state = _first_non_empty(auth_data, "state")
    if not auth_url or not sso_state:
        raise AppError(code="AUTH_FAILED", message="SSO 授权地址获取失败", status_code=502)
    auth_url = _force_sso_reauth_url(str(auth_url), force_login)
    sso_browser_url = settings.auth.SSO_BROWSER_URL
    if sso_browser_url:
        auth_url = auth_url.replace(settings.auth.SSO_BASE_URL, sso_browser_url)
    temp_session = {
        "sso_state": sso_state,
        "redirect_path": _normalize_redirect_path(redirect_path),
        "callback_url": callback_url,
    }
    response = RedirectResponse(url=auth_url, status_code=302)
    _write_sso_temp_cookie(response, temp_session)
    return response


@router.get("/auth/sso/callback")
def auth_sso_callback(request: Request, code: str, state: str) -> RedirectResponse:
    settings = get_settings()
    temp_session_cookie = request.cookies.get(settings.auth.AUTH_TEMP_COOKIE_NAME)
    redirect_path = settings.auth.AUTH_REDIRECT_PATH
    saved_state = None
    callback_url = str(request.url_for("auth_sso_callback"))
    if temp_session_cookie:
        try:
            temp_session = decode_session(temp_session_cookie)
            redirect_path = temp_session.get("redirect_path", settings.auth.AUTH_REDIRECT_PATH)
            saved_state = temp_session.get("sso_state")
            callback_url = str(temp_session.get("callback_url") or callback_url)
        except Exception:
            saved_state = None
    if not saved_state or state != saved_state:
        raise AppError(code="AUTH_FAILED", message="State mismatch - 可能是 CSRF 攻击", status_code=401)
    auth_service = ExternalAuthService()
    token_response = auth_service.exchange_code(code=code, redirect_uri=callback_url)
    token_payload = _extract_data(token_response)
    user_obj = token_response.get("user") if isinstance(token_response.get("user"), dict) else token_payload.get("user")
    if isinstance(user_obj, dict):
        user_payload = user_obj
    else:
        user_payload = {}
    access_token = _first_non_empty(token_payload, "access_token", "accessToken", "token")
    session_id = _first_non_empty(token_payload, "session_id", "sessionId")
    if not session_id:
        session_id = _first_non_empty(user_payload, "session_id", "sessionId")
    session_payload = {}
    if session_id:
        try:
            auth_service.register_client_session(session_id)
        except AppError:
            pass
        try:
            session_response = auth_service.get_session(
                session_id=session_id,
                access_token=access_token,
                use_cache=False,
            )
            session_payload = _extract_data(session_response)
            session_user_obj = session_response.get("user") if isinstance(session_response.get("user"), dict) else None
            if isinstance(session_user_obj, dict):
                session_user = session_user_obj
            else:
                session_user = session_payload
        except AppError:
            session_user = {}
    else:
        session_user = {}
    # _logger.info(f"[SSO DEBUG] token_payload: {token_payload}")
    # _logger.info(f"[SSO DEBUG] user_payload: {user_payload}")
    # _logger.info(f"[SSO DEBUG] session_user: {session_user}")
    merged_user = _merge_user_payloads(token_payload, user_payload, session_user)
    # _logger.info(f"[SSO DEBUG] merged_user: {merged_user}")
    # _logger.info(f"[SSO DEBUG] roles: {merged_user.get('roles')}")
    # _logger.info(f"[SSO DEBUG] permissions: {merged_user.get('permissions') or merged_user.get('authorities')}")
    resolved_user_id = _first_non_empty(merged_user, "user_id", "userId", "id", "username")
    if not resolved_user_id:
        raise AppError(code="AUTH_FAILED", message="SSO 用户信息缺少 user_id", status_code=401)
    principal = authenticate_user_principal(
        user_id=resolved_user_id,
        username=_first_non_empty(merged_user, "username", "name", "nickname", "userId"),
        user_role=_resolve_user_role(merged_user),
        user_token=access_token,
        roles=merged_user.get("roles"),
        permissions=merged_user.get("permissions") or merged_user.get("authorities"),
        auth_source="sso",
        session_id=session_id,
    )
    # _logger.info(f"[SSO DEBUG] principal.roles: {principal.roles}")
    # _logger.info(f"[SSO DEBUG] principal.permissions: {principal.permissions}")
    response = RedirectResponse(url=redirect_path, status_code=302)
    _clear_sso_temp_cookie(response)
    write_session_cookie(response, principal)
    return response


@router.post("/auth/login")
def webapp_login(payload: UserLoginRequest):
    settings = get_settings()
    if settings.auth.AUTH_MODE != "sso":
        password = (payload.password or "").strip()
        if not payload.username or not password:
            raise AppError(code="AUTH_FAILED", message="用户名或密码错误", status_code=401)
        if password != settings.auth.AUTH_STUB_PASSWORD:
            raise AppError(code="AUTH_FAILED", message="用户名或密码错误", status_code=401)
    principal = authenticate_user_principal(
        user_id=payload.user_id,
        username=payload.username,
        user_role=payload.user_role,
        user_token=payload.user_token,
        roles=payload.roles,
        permissions=payload.permissions,
        auth_source="header_stub",
    )
    response = ok(_auth_payload(principal))
    write_session_cookie(response, principal)
    return response


@router.get("/auth/me")
def webapp_me(principal: UserPrincipal = Depends(require_user_principal)):
    return ok(_auth_payload(principal))


def _generate_sso_signature(client_id: str, timestamp: str, body: bytes, secret: str) -> str:
    payload = f"{client_id}\n{timestamp}\n{body.decode()}"
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


@router.post("/auth/sso/logout-callback")
async def sso_logout_callback(request: Request):
    settings = get_settings()
    client_id = request.headers.get("X-SSO-Client-Id")
    timestamp = request.headers.get("X-SSO-Timestamp")
    signature = request.headers.get("X-SSO-Signature")
    
    if not all([client_id, timestamp, signature]):
        raise AppError(code="AUTH_FAILED", message="Missing SSO signature headers", status_code=401)
    
    if abs(time.time() * 1000 - int(timestamp)) > 300000:
        raise AppError(code="AUTH_FAILED", message="Timestamp expired", status_code=401)
    
    body = await request.body()
    expected_sig = _generate_sso_signature(
        client_id, timestamp, body, settings.auth.SSO_CLIENT_SECRET
    )
    if not hmac.compare_digest(signature, expected_sig):
        raise AppError(code="AUTH_FAILED", message="Invalid signature", status_code=401)
    
    data = await request.json()
    user_id = data.get("user_id")
    session_id = data.get("session_id")
    
    _logger.info(f"[SSO Logout Callback] user_id={user_id}, session_id={session_id}")
    
    if session_id:
        from master.app.services.external_auth import _session_cache
        _session_cache.pop(session_id, None)
        _logger.info(f"[SSO Logout Callback] Cleared session cache for session_id={session_id}")
    from master.app.services.external_auth import _api_token_cache
    _api_token_cache.clear()
    _logger.info("[SSO Logout Callback] Cleared api token cache")
    
    return ok({"status": "ok"})


@router.get("/auth/logout")
def auth_logout(request: Request, redirect_path: str | None = Query(default="/api/v1/webapp/login-page")):
    settings = get_settings()
    normalized_redirect_path = _normalize_redirect_path(redirect_path)
    sso_logout_url = None
    session_id = None
    cookie_value = request.cookies.get(settings.auth.AUTH_COOKIE_NAME)
    if cookie_value:
        try:
            payload = decode_session(cookie_value)
            session_id = _first_non_empty(payload, "session_id", "sessionId")
        except Exception:
            session_id = None
    if settings.auth.AUTH_MODE == "sso":
        sso_logout_url = _build_sso_logout_url(request, normalized_redirect_path)
        from master.app.services.external_auth import _api_token_cache
        _api_token_cache.clear()
        _logger.info("[Logout] Cleared api token cache")
        if session_id:
            from master.app.services.external_auth import _session_cache
            _session_cache.pop(session_id, None)
            _logger.info(f"[Logout] Cleared session cache for session_id={session_id}")
            auth_service = ExternalAuthService()
            try:
                auth_service.logout_session(session_id)
            except AppError:
                pass

    response = ok(
        {
            "logged_out": True,
            "redirect_path": normalized_redirect_path,
            "sso_logout_url": sso_logout_url,
            "session_id": session_id,
        }
    )
    _clear_sso_temp_cookie(response)
    clear_session_cookie(response)
    _clear_identity_cookies(response, request)
    return response
