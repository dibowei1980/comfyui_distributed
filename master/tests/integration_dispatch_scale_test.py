import os
import random
import time
import unittest
from typing import Any

from sqlalchemy import text

from master.tests import test_stage_b_api


@unittest.skipUnless(os.getenv("RUN_DISPATCH_SOAK", "0") == "1", "dispatch soak disabled")
class DispatchScaleIntegrationTests(unittest.TestCase):
    client: Any
    SessionLocal: Any
    worker_headers: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        test_stage_b_api.StageBApiTests.setUpClass()
        cls.client = test_stage_b_api.StageBApiTests.client
        cls.SessionLocal = test_stage_b_api.StageBApiTests.SessionLocal
        cls.worker_headers = test_stage_b_api.StageBApiTests.worker_headers

    @classmethod
    def tearDownClass(cls) -> None:
        test_stage_b_api.StageBApiTests.tearDownClass()

    def setUp(self) -> None:
        helper = test_stage_b_api.StageBApiTests(methodName="runTest")
        helper.setUp()

    def test_dispatch_soak_no_loss_no_duplicate(self):
        worker_count = max(1, int(os.getenv("DISPATCH_SOAK_WORKERS", "2000")))
        task_count = max(1, int(os.getenv("DISPATCH_SOAK_TASKS", "10000")))
        duration_sec = max(60, int(os.getenv("DISPATCH_SOAK_DURATION_SEC", str(24 * 60 * 60))))
        ack_drop_ratio = min(0.9, max(0.0, float(os.getenv("DISPATCH_SOAK_ACK_DROP_RATIO", "0.02"))))
        start_ts = time.time()

        for idx in range(worker_count):
            wid = f"worker-soak-{idx}"
            reg = self.client.post(
                "/internal/v1/worker/register",
                json={
                    "worker_id": wid,
                    "hostname": f"host-soak-{idx}",
                    "ip": "127.0.0.1",
                    "max_concurrency": 8,
                    "gpus": [],
                },
                headers=self.worker_headers,
            )
            self.assertEqual(reg.status_code, 200)

        for idx in range(task_count):
            req = self.client.post(
                "/api/v1/task",
                json={
                    "client_request_id": f"req-soak-{idx}",
                    "priority": random.randint(0, 10),
                    "workflow_json": {"nodes": [{"id": idx}]},
                },
            )
            self.assertEqual(req.status_code, 200)

        completed_task_ids: set[int] = set()
        dispatch_seen_count: dict[int, int] = {}
        worker_ids = [f"worker-soak-{idx}" for idx in range(worker_count)]
        while time.time() - start_ts < duration_sec:
            all_done = False
            with self.SessionLocal() as db:
                row = db.execute(
                    text("SELECT COUNT(1) AS cnt FROM tasks WHERE status IN ('pending', 'assigned', 'running')"),
                ).fetchone()
                all_done = bool(row is not None and int(row.cnt) == 0)
            if all_done:
                break
            for wid in worker_ids:
                hb = self.client.post(
                    "/internal/v1/worker/heartbeat",
                    json={"worker_id": wid},
                    headers=self.worker_headers,
                )
                self.assertEqual(hb.status_code, 200)
                dispatch = hb.json()["data"]["dispatch"]
                items = dispatch.get("tasks") or []
                if not items:
                    continue
                ack_items = []
                for item in items:
                    task_id = int(item["task_id"])
                    dispatch_seen_count[task_id] = int(dispatch_seen_count.get(task_id, 0)) + 1
                    if random.random() < ack_drop_ratio:
                        continue
                    ack_items.append({"task_id": task_id, "accepted": True, "eta_sec": 1})
                if ack_items:
                    ack = self.client.post(
                        "/internal/v1/worker/task/ack",
                        json={"worker_id": wid, "items": ack_items},
                        headers=self.worker_headers,
                    )
                    self.assertEqual(ack.status_code, 200)
                    for ack_item in ack_items:
                        task_id = int(ack_item["task_id"])
                        report = self.client.post(
                            f"/internal/v1/worker/task/{task_id}/report",
                            json={"worker_id": wid, "status": "succeeded", "outputs": []},
                            headers=self.worker_headers,
                        )
                        self.assertEqual(report.status_code, 200)
                        completed_task_ids.add(task_id)
            time.sleep(0.05)

        with self.SessionLocal() as db:
            remain = db.execute(text("SELECT COUNT(1) AS cnt FROM tasks WHERE status != 'succeeded'")).scalar_one()
            dup = db.execute(
                text(
                    """
                    SELECT COUNT(1)
                    FROM (
                        SELECT client_request_id, COUNT(1) AS c
                        FROM tasks
                        GROUP BY client_request_id
                        HAVING c > 1
                    ) t
                    """
                )
            ).scalar_one()
        self.assertEqual(int(remain), 0)
        self.assertEqual(int(dup), 0)
        self.assertEqual(len(completed_task_ids), task_count)
        self.assertEqual(sum(1 for c in dispatch_seen_count.values() if c > 0), task_count)
