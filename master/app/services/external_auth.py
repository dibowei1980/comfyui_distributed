import hashlib
import json
import time
from typing import Any
from urllib import error, parse, request

from master.app.core.errors import AppError
from shared.config import get_settings

_session_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_api_token_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def _join_url(base_url: str, path: str) -> str:
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    data = None
    request_headers = {"Accept": "application/json"}
    
    # 对于 GET 请求，将 payload 作为查询参数添加到 URL 中
    if method.upper() == "GET" and payload is not None:
        import urllib.parse
        query_string = urllib.parse.urlencode(payload)
        if "?" in url:
            url += "&" + query_string
        else:
            url += "?" + query_string
    elif payload is not None:
        # 对于其他请求，将 payload 作为请求体
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    
    if headers:
        request_headers.update(headers)
    
    req = request.Request(url=url, data=data, method=method.upper(), headers=request_headers)
    try:
        with request.urlopen(req, timeout=settings.auth.AUTH_HTTP_TIMEOUT_SEC) as resp:
            body = resp.read().decode("utf-8")
    except error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")
        raise AppError(code="AUTH_UPSTREAM_ERROR", message=detail or str(exc), status_code=502) from exc
    except error.URLError as exc:
        raise AppError(code="AUTH_UPSTREAM_UNAVAILABLE", message=str(exc.reason), status_code=502) from exc
    try:
        return json.loads(body or "{}")
    except json.JSONDecodeError as exc:
        raise AppError(code="AUTH_UPSTREAM_INVALID", message="invalid auth upstream response", status_code=502) from exc


class ExternalAuthService:
    def __init__(self) -> None:
        self.settings = get_settings()

    def get_auth_url(self, redirect_uri: str) -> dict[str, Any]:
        return _http_json(
            "GET",
            _join_url(self.settings.auth.SSO_BASE_URL, self.settings.auth.SSO_AUTH_URL_PATH),
            payload={
                "client_id": self.settings.auth.SSO_CLIENT_ID,
                "redirect_uri": redirect_uri,
            }
        )

    def exchange_code(self, code: str, redirect_uri: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": code,
            "client_id": self.settings.auth.SSO_CLIENT_ID,
        }
        if redirect_uri:
            payload["redirect_uri"] = redirect_uri
        if self.settings.auth.SSO_CLIENT_SECRET:
            payload["client_secret"] = self.settings.auth.SSO_CLIENT_SECRET
        return _http_json(
            "POST",
            _join_url(self.settings.auth.SSO_BASE_URL, self.settings.auth.SSO_TOKEN_PATH),
            payload=payload,
        )

    def get_session(self, session_id: str, access_token: str | None = None, use_cache: bool = True) -> dict[str, Any]:
        cache_ttl = self.settings.auth.AUTH_CACHE_TTL_SEC
        now = time.time()
        cached = _session_cache.get(session_id)
        if use_cache and cached and cached[0] > now:
            return cached[1]
        url = _join_url(
            self.settings.auth.SSO_BASE_URL,
            f"{self.settings.auth.SSO_SESSION_PATH.rstrip('/')}/{parse.quote(session_id)}",
        )
        headers = {
            "X-Client-Id": self.settings.auth.SSO_CLIENT_ID,
            "X-Client-Secret": self.settings.auth.SSO_CLIENT_SECRET,
        }
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        payload = _http_json("GET", url, headers=headers)
        if cache_ttl > 0:
            _session_cache[session_id] = (now + cache_ttl, payload)
        return payload

    def register_client_session(self, session_id: str) -> dict[str, Any]:
        payload = _http_json(
            "POST",
            _join_url(self.settings.auth.SSO_BASE_URL, self.settings.auth.SSO_REGISTER_CLIENT_PATH),
            payload={
                "session_id": session_id,
                "client_id": self.settings.auth.SSO_CLIENT_ID,
                "callback_url": self.settings.auth.SSO_LOGOUT_CALLBACK_URL,
            },
            headers={
                "X-Client-Id": self.settings.auth.SSO_CLIENT_ID,
                "X-Client-Secret": self.settings.auth.SSO_CLIENT_SECRET,
            },
        )
        _session_cache.pop(session_id, None)
        return payload

    def validate_api_token(self, api_token: str, use_cache: bool = True) -> dict[str, Any]:
        normalized_token = str(api_token or "").strip()
        if not normalized_token:
            raise AppError(code="AUTH_FAILED", message="authentication required", status_code=401)
        cache_ttl = self.settings.auth.AUTH_CACHE_TTL_SEC
        now = time.time()
        cache_key = hashlib.sha256(normalized_token.encode("utf-8")).hexdigest()
        cached = _api_token_cache.get(cache_key)
        if use_cache and cached and cached[0] > now:
            return cached[1]
        payload = _http_json(
            "POST",
            _join_url(self.settings.auth.SSO_BASE_URL, self.settings.auth.SSO_API_TOKEN_VALIDATE_PATH),
            payload={"apiToken": normalized_token},
        )
        if cache_ttl > 0:
            _api_token_cache[cache_key] = (now + cache_ttl, payload)
        return payload

    def logout_session(self, session_id: str) -> dict[str, Any]:
        payload = _http_json(
            "POST",
            _join_url(self.settings.auth.SSO_BASE_URL, self.settings.auth.SSO_LOGOUT_PATH),
            payload={"client_id": self.settings.auth.SSO_CLIENT_ID},
            headers={"X-Session-Id": session_id},
        )
        _session_cache.pop(session_id, None)
        return payload
