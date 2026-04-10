import argparse
import json
import mimetypes
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from uuid import uuid4


def _read_json_response(resp: urllib.response.addinfourl) -> dict:
    raw = resp.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def _http_json(method: str, url: str, *, headers: dict[str, str] | None = None, payload: dict | None = None) -> dict:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url=url, method=method, data=body)
    if payload is not None:
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            return _read_json_response(resp)
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} failed: {exc.code} {details}") from exc


def _http_upload_file(url: str, *, file_path: Path, headers: dict[str, str] | None = None) -> dict:
    boundary = f"----ComfyBoundary{uuid4().hex}"
    content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    file_bytes = file_path.read_bytes()
    body = (
        f"--{boundary}\r\n".encode("utf-8")
        + f'Content-Disposition: form-data; name="file"; filename="{file_path.name}"\r\n'.encode("utf-8")
        + f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
        + file_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8")
    )
    request = urllib.request.Request(url=url, method="POST", data=body)
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=120) as resp:
            return _read_json_response(resp)
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"POST {url} failed: {exc.code} {details}") from exc


def _bearer_headers(api_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_token}"}


def _load_webapp(base_url: str, *, webapp_id: str, api_token: str) -> dict:
    encoded_id = urllib.parse.quote(webapp_id, safe="")
    return _http_json(
        "GET",
        f"{base_url.rstrip('/')}/api/v1/webapp/{encoded_id}?scope=published",
        headers=_bearer_headers(api_token),
    )


def _upload_image(base_url: str, *, image_path: Path, api_token: str) -> dict:
    return _http_upload_file(
        f"{base_url.rstrip('/')}/api/v1/resource/upload",
        file_path=image_path,
        headers=_bearer_headers(api_token),
    )


def _submit_webapp_task(
    base_url: str,
    *,
    webapp_id: str,
    api_token: str,
    node_info_list: list[dict],
    client_request_id: str,
) -> dict:
    encoded_id = urllib.parse.quote(webapp_id, safe="")
    return _http_json(
        "POST",
        f"{base_url.rstrip('/')}/api/v1/webapp/{encoded_id}/task",
        headers=_bearer_headers(api_token),
        payload={
            "client_request_id": client_request_id,
            "priority": 0,
            "nodeInfoList": node_info_list,
        },
    )


def _query_task(base_url: str, *, task_id: str, api_token: str) -> dict:
    return _http_json(
        "GET",
        f"{base_url.rstrip('/')}/api/v1/task/{task_id}",
        headers=_bearer_headers(api_token),
    )


def _prepare_node_info_list(webapp: dict, *, uploaded_file_name: str, original_filename: str) -> list[dict]:
    items = webapp.get("data", {}).get("nodeInfoList") or []
    if not isinstance(items, list) or not items:
        raise RuntimeError("webapp nodeInfoList is empty")
    prepared: list[dict] = []
    image_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        entry = dict(item)
        if str(entry.get("fieldType", "")).upper() == "IMAGE":
            entry["fieldValue"] = uploaded_file_name
            entry["originalFilename"] = original_filename
            image_count += 1
        prepared.append(entry)
    if image_count == 0:
        raise RuntimeError("webapp has no IMAGE field to override")
    return prepared


def run_smoke(
    *,
    base_url: str,
    api_token: str,
    webapp_id: str,
    image_path: Path,
    poll_timeout_sec: float,
    poll_interval_sec: float,
) -> dict:
    if not image_path.exists():
        raise FileNotFoundError(str(image_path))
    webapp = _load_webapp(base_url, webapp_id=webapp_id, api_token=api_token)
    upload = _upload_image(base_url, image_path=image_path, api_token=api_token)
    upload_data = upload.get("data") or {}
    uploaded_file_name = str(upload_data.get("fileName") or "").strip()
    if not uploaded_file_name:
        raise RuntimeError(f"upload response missing fileName: {json.dumps(upload, ensure_ascii=False)}")
    node_info_list = _prepare_node_info_list(
        webapp,
        uploaded_file_name=uploaded_file_name,
        original_filename=image_path.name,
    )
    client_request_id = f"webapp-api-token-smoke-{uuid4().hex}"
    submit = _submit_webapp_task(
        base_url,
        webapp_id=webapp_id,
        api_token=api_token,
        node_info_list=node_info_list,
        client_request_id=client_request_id,
    )
    task_id = str(submit.get("data", {}).get("task_id", "")).strip()
    if not task_id:
        raise RuntimeError(f"submit response missing task_id: {json.dumps(submit, ensure_ascii=False)}")
    deadline = time.time() + max(0.0, poll_timeout_sec)
    last_task = {}
    query_error = ""
    while time.time() < deadline:
        try:
            last_task = _query_task(base_url, task_id=task_id, api_token=api_token).get("data", {})
        except RuntimeError as exc:
            query_error = str(exc)
            break
        status = str(last_task.get("status", "")).lower()
        if status and status not in {"pending", "queued", "assigned", "running"}:
            break
        time.sleep(max(0.1, poll_interval_sec))
    return {
        "base_url": base_url,
        "webapp_id": webapp_id,
        "image_path": str(image_path),
        "uploaded_file_name": uploaded_file_name,
        "client_request_id": client_request_id,
        "task_id": task_id,
        "task_status": str(last_task.get("status", "")),
        "task_detail": last_task,
        "query_error": query_error,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--webapp-id", default="wa-webapp")
    parser.add_argument("--image-path", default=r"d:\downloads\微信图片_20251120164929.png")
    parser.add_argument("--poll-timeout-sec", type=float, default=5.0)
    parser.add_argument("--poll-interval-sec", type=float, default=0.5)
    parser.add_argument("--api-token", default=os.getenv("COMFY_API_TOKEN", ""))
    args = parser.parse_args()
    api_token = str(args.api_token or "").strip()
    if not api_token:
        raise SystemExit("missing api token, pass --api-token or set COMFY_API_TOKEN")
    result = run_smoke(
        base_url=args.base_url,
        api_token=api_token,
        webapp_id=args.webapp_id,
        image_path=Path(args.image_path),
        poll_timeout_sec=args.poll_timeout_sec,
        poll_interval_sec=args.poll_interval_sec,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
