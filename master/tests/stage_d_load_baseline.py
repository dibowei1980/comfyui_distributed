import argparse
import json
import threading
import time
import urllib.request
from collections import deque

from shared.timezone import now_utc8


def _http_json(method: str, url: str, payload: dict | None = None) -> dict:
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url=url, method=method, data=body)
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8")) if raw else {}


def _submit_task(base_url: str, request_id: str, webapp_id: str | None) -> str:
    payload: dict = {
        "client_request_id": request_id,
        "priority": 10,
        "workflow_json": {"nodes": [{"id": 1, "inputs": {"prompt": request_id}}]},
    }
    if webapp_id:
        payload["webapp_id"] = webapp_id
    resp = _http_json("POST", f"{base_url.rstrip('/')}/api/v1/task", payload)
    return str(resp.get("data", {}).get("task_id", ""))


def _query_task(base_url: str, task_id: str) -> dict:
    return _http_json("GET", f"{base_url.rstrip('/')}/api/v1/task/{task_id}")


def run_baseline(
    *,
    base_url: str,
    concurrency: int,
    total: int,
    webapp_id: str | None,
    poll_interval_sec: float,
) -> dict:
    started_at = time.time()
    lock = threading.Lock()
    queue = deque(range(total))
    task_ids: list[str] = []

    def submitter(worker_no: int) -> None:
        while True:
            with lock:
                if not queue:
                    return
                idx = queue.popleft()
            request_id = f"stage-d-load-{worker_no}-{idx}"
            task_id = _submit_task(base_url, request_id, webapp_id)
            if task_id:
                with lock:
                    task_ids.append(task_id)

    threads = [threading.Thread(target=submitter, args=(idx,), daemon=True) for idx in range(max(1, concurrency))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    pending = set(task_ids)
    completed = 0
    failed = 0
    cancelled = 0
    latencies_ms: list[int] = []
    task_started_ts = {task_id: time.time() for task_id in task_ids}
    while pending:
        done_round: list[str] = []
        for task_id in list(pending):
            task = _query_task(base_url, task_id).get("data", {})
            status = str(task.get("status", "")).lower()
            if status in {"queued", "assigned", "running", "pending"}:
                continue
            done_round.append(task_id)
            latency = int((time.time() - task_started_ts.get(task_id, started_at)) * 1000)
            latencies_ms.append(latency)
            if status == "completed":
                completed += 1
            elif status == "cancelled":
                cancelled += 1
            else:
                failed += 1
        for task_id in done_round:
            pending.discard(task_id)
        if pending:
            time.sleep(max(0.1, poll_interval_sec))

    duration_sec = max(0.001, time.time() - started_at)
    p95 = sorted(latencies_ms)[int(max(0, len(latencies_ms) * 0.95 - 1))] if latencies_ms else 0
    return {
        "run_id": now_utc8().strftime("%Y%m%dT%H%M%S%z"),
        "base_url": base_url,
        "scenario": "stage-d-baseline",
        "total_submitted": len(task_ids),
        "completed": completed,
        "failed": failed,
        "cancelled": cancelled,
        "duration_sec": round(duration_sec, 3),
        "throughput_tps": round(len(task_ids) / duration_sec, 3),
        "latency_p95_ms": p95,
        "latency_max_ms": max(latencies_ms) if latencies_ms else 0,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--total", type=int, default=50)
    parser.add_argument("--webapp-id", default="")
    parser.add_argument("--poll-interval-sec", type=float, default=0.5)
    parser.add_argument("--result-file", default="stage_d_load_result.json")
    args = parser.parse_args()

    result = run_baseline(
        base_url=args.base_url,
        concurrency=max(1, args.concurrency),
        total=max(1, args.total),
        webapp_id=args.webapp_id.strip() or None,
        poll_interval_sec=max(0.1, args.poll_interval_sec),
    )
    with open(args.result_file, "w", encoding="utf-8") as wf:
        json.dump(result, wf, ensure_ascii=False, indent=2)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
