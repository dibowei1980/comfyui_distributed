import base64
import hashlib
import hmac
import json
import time

from master.app.core.errors import AppError
from shared.config import get_settings


def _urlsafe_b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")


def _urlsafe_b64decode(raw: str) -> bytes:
    padding = "=" * (-len(raw) % 4)
    return base64.urlsafe_b64decode(f"{raw}{padding}".encode("utf-8"))


def _session_secret() -> bytes:
    settings = get_settings()
    secret = settings.auth.AUTH_SESSION_SECRET or settings.security.INTERNAL_API_KEY or settings.security.WORKER_TOKEN
    if not secret:
        secret = f"{settings.app.APP_NAME}:{settings.http.PORT}"
    return secret.encode("utf-8")


def _sign(payload: str) -> str:
    return _urlsafe_b64encode(hmac.new(_session_secret(), payload.encode("utf-8"), hashlib.sha256).digest())


def encode_session(payload: dict) -> str:
    body = _urlsafe_b64encode(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    return f"{body}.{_sign(body)}"


def decode_session(token: str) -> dict:
    body, sep, signature = token.partition(".")
    if not body or not sep or not signature:
        raise AppError(code="AUTH_FAILED", message="invalid session token", status_code=401)
    if not hmac.compare_digest(_sign(body), signature):
        raise AppError(code="AUTH_FAILED", message="invalid session signature", status_code=401)
    try:
        payload = json.loads(_urlsafe_b64decode(body).decode("utf-8"))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AppError(code="AUTH_FAILED", message="invalid session payload", status_code=401) from exc
    expires_at = int(payload.get("expires_at") or 0)
    if expires_at and expires_at < int(time.time()):
        raise AppError(code="AUTH_FAILED", message="session expired", status_code=401)
    return payload


def build_state_token(redirect_path: str | None = None) -> str:
    settings = get_settings()
    now = int(time.time())
    payload = {
        "kind": "sso_state",
        "redirect_path": redirect_path or settings.auth.AUTH_REDIRECT_PATH,
        "issued_at": now,
        "expires_at": now + min(settings.auth.AUTH_COOKIE_MAX_AGE_SEC, 600),
    }
    return encode_session(payload)


def decode_state_token(token: str) -> dict:
    payload = decode_session(token)
    if payload.get("kind") != "sso_state":
        raise AppError(code="AUTH_FAILED", message="invalid state token", status_code=401)
    return payload
