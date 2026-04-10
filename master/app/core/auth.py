import hashlib
import hmac
import time
from dataclasses import dataclass
from typing import Callable

from fastapi import Depends, Header, Request, Response

from master.app.core.auth_session import decode_session, encode_session
from master.app.core.errors import AppError
from master.app.core.responses import request_id_value
from master.app.services.external_auth import ExternalAuthService
from shared.config import get_settings


@dataclass
class UserPrincipal:
    user_id: str
    username: str
    user_role: str
    user_token: str
    auth_source: str
    session_id: str = ""
    roles: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()

    @property
    def is_admin(self) -> bool:
        settings = get_settings()
        admin_roles = {item.strip() for item in settings.auth.AUTH_SUPER_ADMIN_ROLES.split(",") if item.strip()}
        role_pool = {self.user_role.lower(), *(role.lower() for role in self.roles)}
        normalized_admin_roles = {item.lower() for item in admin_roles}
        return bool(role_pool & normalized_admin_roles)

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions


UserAuthVerifier = Callable[[str, str], bool]
_user_auth_verifier: UserAuthVerifier | None = None


def hash_worker_token(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def verify_worker_token_hash(token: str, token_hash: str) -> bool:
    if not token_hash:
        return False
    expected = hash_worker_token(token)
    return hmac.compare_digest(expected, token_hash)


def require_worker_token(x_worker_token: str = Header(default="")) -> str:
    settings = get_settings()
    if not settings.security.WORKER_TOKEN:
        return x_worker_token
    if not x_worker_token or x_worker_token != settings.security.WORKER_TOKEN:
        raise AppError(
            code="AUTH_FAILED",
            message="invalid worker token",
            status_code=401,
        )
    _ = request_id_value()
    return x_worker_token


def set_user_auth_verifier(verifier: UserAuthVerifier | None) -> None:
    global _user_auth_verifier
    _user_auth_verifier = verifier


def _verify_user_token(user_id: str, user_token: str) -> bool:
    if not user_token:
        return True
    if _user_auth_verifier is None:
        return True
    return bool(_user_auth_verifier(user_id, user_token))


def _normalize_items(values: list[str] | tuple[str, ...] | str | None) -> tuple[str, ...]:
    if values is None:
        return ()
    raw_items = values if isinstance(values, (list, tuple)) else str(values).split(",")
    normalized = []
    for item in raw_items:
        value = str(item or "").strip()
        if value and value not in normalized:
            normalized.append(value)
    return tuple(normalized)


def _normalize_permissions(
    permissions: list[str] | tuple[str, ...] | str | None,
    roles: tuple[str, ...],
) -> tuple[str, ...]:
    normalized = list(_normalize_items(permissions))
    for role in roles:
        if ":" in role and role not in normalized:
            normalized.append(role)
    return tuple(normalized)


def _extract_remote_data(payload: dict | None) -> dict:
    if not isinstance(payload, dict):
        return {}
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


def _extract_remote_user(payload: dict | None) -> dict:
    data = _extract_remote_data(payload)
    user = data.get("user") if isinstance(data, dict) else None
    if isinstance(user, dict):
        return _extract_remote_data(user)
    return data


def _first_non_empty(payload: dict, *keys: str) -> str:
    for key in keys:
        value = payload.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _resolve_user_role(payload: dict, fallback: str) -> str:
    direct_role = _first_non_empty(payload, "user_role", "userRole", "role")
    if direct_role:
        return direct_role
    roles = payload.get("roles")
    if isinstance(roles, list):
        for item in roles:
            value = str(item or "").strip()
            if value:
                return value
    return fallback


def _extract_bearer_token(authorization: str | None) -> str:
    value = str(authorization or "").strip()
    if not value:
        return ""
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def _is_remote_active(payload: dict | None) -> bool:
    candidates = []
    data = _extract_remote_data(payload)
    if isinstance(payload, dict):
        candidates.append(payload.get("active"))
    if isinstance(data, dict):
        candidates.append(data.get("active"))
    for item in candidates:
        if isinstance(item, bool):
            return item
        if isinstance(item, (int, float)):
            return bool(item)
        text = str(item or "").strip().lower()
        if text in {"1", "true", "yes", "active"}:
            return True
        if text in {"0", "false", "no", "inactive"}:
            return False
    return False


def _normalize_remote_permissions(
    permissions: list[str] | tuple[str, ...] | str | None,
    roles: tuple[str, ...],
) -> tuple[str, ...]:
    normalized = list(_normalize_permissions(permissions, roles))
    settings = get_settings()
    admin_roles = {item.lower() for item in _normalize_items(settings.auth.AUTH_SUPER_ADMIN_ROLES)}
    role_pool = {item.lower() for item in roles}
    if admin_roles & role_pool:
        for item in ("comfy_master:execute", "comfy_master:create", "comfy_master:modify", "comfy_master:delete"):
            if item not in normalized:
                normalized.append(item)
    return tuple(normalized)


def authenticate_user_principal(
    user_id: str,
    username: str | None,
    user_role: str | None,
    user_token: str | None,
    roles: list[str] | tuple[str, ...] | str | None = None,
    permissions: list[str] | tuple[str, ...] | str | None = None,
    auth_source: str | None = None,
    session_id: str | None = None,
) -> UserPrincipal:
    normalized_user_id = (user_id or "").strip()
    if not normalized_user_id:
        raise AppError(code="AUTH_FAILED", message="authentication required", status_code=401)
    normalized_username = (username or "").strip() or normalized_user_id
    normalized_role = (user_role or "user").strip() or "user"
    normalized_token = (user_token or "").strip()
    if not _verify_user_token(normalized_user_id, normalized_token):
        raise AppError(code="AUTH_FAILED", message="invalid user token", status_code=401)
    normalized_roles = _normalize_items(roles)
    normalized_permissions = _normalize_permissions(permissions, normalized_roles)
    source = auth_source or ("external" if _user_auth_verifier is not None else "local_stub")
    return UserPrincipal(
        user_id=normalized_user_id,
        username=normalized_username,
        user_role=normalized_role,
        user_token=normalized_token,
        auth_source=source,
        session_id=(session_id or "").strip(),
        roles=normalized_roles,
        permissions=normalized_permissions,
    )


def principal_to_payload(principal: UserPrincipal) -> dict:
    settings = get_settings()
    now = int(time.time())
    return {
        "user_id": principal.user_id,
        "username": principal.username,
        "user_role": principal.user_role,
        "user_token": principal.user_token,
        "auth_source": principal.auth_source,
        "session_id": principal.session_id,
        "roles": list(principal.roles),
        "permissions": list(principal.permissions),
        "issued_at": now,
        "expires_at": now + settings.auth.AUTH_COOKIE_MAX_AGE_SEC,
    }


def write_session_cookie(response: Response, principal: UserPrincipal) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.auth.AUTH_COOKIE_NAME,
        value=encode_session(principal_to_payload(principal)),
        max_age=settings.auth.AUTH_COOKIE_MAX_AGE_SEC,
        httponly=True,
        secure=True,
        samesite="lax",
        path=settings.auth.AUTH_COOKIE_PATH,
        domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.set_cookie(
        key=settings.auth.AUTH_COOKIE_NAME,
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
        key=settings.auth.AUTH_COOKIE_NAME,
        path=settings.auth.AUTH_COOKIE_PATH,
        domain=settings.auth.AUTH_COOKIE_DOMAIN or None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def principal_from_session_payload(payload: dict) -> UserPrincipal:
    return authenticate_user_principal(
        user_id=payload.get("user_id", ""),
        username=payload.get("username"),
        user_role=payload.get("user_role"),
        user_token=payload.get("user_token"),
        roles=payload.get("roles"),
        permissions=payload.get("permissions"),
        auth_source=payload.get("auth_source") or "sso",
        session_id=payload.get("session_id"),
    )


def resolve_user_principal_from_request(
    request: Request,
    x_user_id: str = "",
    x_user_name: str = "",
    x_user_role: str = "user",
    x_user_token: str = "",
    x_user_roles: str = "",
    x_user_permissions: str = "",
    authorization: str = "",
) -> UserPrincipal:
    settings = get_settings()
    cookie_value = request.cookies.get(settings.auth.AUTH_COOKIE_NAME)
    if cookie_value:
        payload = decode_session(cookie_value)
        principal = principal_from_session_payload(payload)
        if settings.auth.AUTH_MODE == "sso" and principal.auth_source == "sso" and principal.session_id:
            auth_service = ExternalAuthService()
            session_payload = {}
            try:
                session_payload = auth_service.get_session(
                    principal.session_id,
                    access_token=principal.user_token or None,
                )
            except AppError:
                try:
                    auth_service.register_client_session(principal.session_id)
                    session_payload = auth_service.get_session(
                        principal.session_id,
                        access_token=principal.user_token or None,
                        use_cache=False,
                    )
                except AppError:
                    session_payload = {}
            session_user = _extract_remote_user(session_payload)
            merged_user = {}
            if isinstance(session_user, dict):
                merged_user.update(session_user)
            principal = authenticate_user_principal(
                user_id=_first_non_empty(merged_user, "user_id", "userId", "id", "username") or principal.user_id,
                username=_first_non_empty(merged_user, "username", "name", "nickname", "userId") or principal.username,
                user_role=_resolve_user_role(merged_user, principal.user_role),
                user_token=principal.user_token,
                roles=merged_user.get("roles") or principal.roles,
                permissions=merged_user.get("permissions") or merged_user.get("authorities") or principal.permissions,
                auth_source="sso",
                session_id=principal.session_id,
            )
        return principal
    bearer_token = _extract_bearer_token(authorization)
    if settings.auth.AUTH_MODE == "sso" and bearer_token:
        auth_service = ExternalAuthService()
        token_payload = auth_service.validate_api_token(bearer_token)
        if not _is_remote_active(token_payload):
            raise AppError(code="AUTH_FAILED", message="invalid api token", status_code=401)
        token_user = _extract_remote_user(token_payload)
        roles = _normalize_items(token_user.get("roles"))
        permissions = _normalize_remote_permissions(
            token_user.get("permissions") or token_user.get("authorities"),
            roles,
        )
        return authenticate_user_principal(
            user_id=_first_non_empty(token_user, "user_id", "userId", "id", "username"),
            username=_first_non_empty(token_user, "username", "name", "nickname", "userId"),
            user_role=_resolve_user_role(token_user, "user"),
            user_token=bearer_token,
            roles=roles,
            permissions=permissions,
            auth_source="sso_api_token",
        )
    if settings.auth.AUTH_ALLOW_HEADER_FALLBACK or settings.auth.AUTH_MODE == "header_stub":
        if not str(x_user_id or "").strip():
            raise AppError(code="AUTH_FAILED", message="authentication required", status_code=401)
        return authenticate_user_principal(
            user_id=x_user_id,
            username=x_user_name,
            user_role=x_user_role,
            user_token=x_user_token,
            roles=x_user_roles,
            permissions=x_user_permissions,
            auth_source="header_stub",
        )
    raise AppError(code="AUTH_FAILED", message="authentication required", status_code=401)


def require_user_principal(
    request: Request,
    authorization: str = Header(default=""),
    x_user_id: str = Header(default=""),
    x_user_name: str = Header(default=""),
    x_user_role: str = Header(default="user"),
    x_user_token: str = Header(default=""),
    x_user_roles: str = Header(default=""),
    x_user_permissions: str = Header(default=""),
) -> UserPrincipal:
    _ = request_id_value()
    return resolve_user_principal_from_request(
        request=request,
        authorization=authorization,
        x_user_id=x_user_id,
        x_user_name=x_user_name,
        x_user_role=x_user_role,
        x_user_token=x_user_token,
        x_user_roles=x_user_roles,
        x_user_permissions=x_user_permissions,
    )


def require_permission(permission: str) -> Callable[[UserPrincipal], UserPrincipal]:
    def dependency(principal: UserPrincipal = Depends(require_user_principal)) -> UserPrincipal:
        if not principal.has_permission(permission):
            raise AppError(code="AUTH_FORBIDDEN", message=f"missing permission: {permission}", status_code=403)
        return principal

    return dependency
