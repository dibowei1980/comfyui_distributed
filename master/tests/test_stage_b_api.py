import importlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from sqlalchemy import text

from master.app.core.errors import AppError
from master.app.repositories.task_repo import TaskRepository
from master.app.repositories.worker_repo import WorkerRepository
from master.app.schemas.preheat_plan import PreheatPlan
from master.app.services.worker_service import _gpu_sync_processor
from shared.config.settings import get_settings
from shared.timezone import isoformat_utc8, now_utc8


class StageBApiTests(unittest.TestCase):
    """Stage B/C/D 核心 API 集成测试，覆盖派单、恢复、热度调度与衰减行为。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir_path = Path(tempfile.mkdtemp())
        source_db = Path(__file__).resolve().parents[2] / "comfyui.db"
        cls._test_db_path = cls._tmpdir_path / "test_stage_b_api.db"
        shutil.copy2(source_db, cls._test_db_path)
        os.environ["STORAGE_FILE_MODEL_ROOT"] = (cls._tmpdir_path / "models").as_posix()
        os.environ["STORAGE_FILE_INPUT_ROOT"] = (cls._tmpdir_path / "proxy_inputs").as_posix()
        os.environ["DB_DSN"] = f"sqlite:///{cls._test_db_path.as_posix()}"
        os.environ["WORKER_TOKEN"] = ""
        os.environ["ASSIGNED_EXPIRE_SEC"] = "10"
        os.environ["RECOVERY_SCAN_INTERVAL_SEC"] = "1"
        get_settings.cache_clear()
        with sqlite3.connect(cls._test_db_path.as_posix()) as conn:
            worker_cols = {row[1] for row in conn.execute("PRAGMA table_info(workers)").fetchall()}
            task_cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            webapp_cols = {row[1] for row in conn.execute("PRAGMA table_info(webapp_workflows)").fetchall()}
            gpu_cols = {row[1] for row in conn.execute("PRAGMA table_info(worker_gpus)").fetchall()}
            if "consecutive_timeout_count" not in worker_cols:
                conn.execute(
                    "ALTER TABLE workers ADD COLUMN consecutive_timeout_count INTEGER NOT NULL DEFAULT 0"
                )
            if "last_webapp_id" not in worker_cols:
                conn.execute("ALTER TABLE workers ADD COLUMN last_webapp_id VARCHAR(128)")
            if "timeout_at" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN timeout_at DATETIME")
            if "last_progress_at" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN last_progress_at DATETIME")
            if "schedule_attempt" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN schedule_attempt INTEGER NOT NULL DEFAULT 0")
            if "webapp_id" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN webapp_id VARCHAR(128)")
            if "webapp_node_info" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN webapp_node_info JSON")
            if webapp_cols and "owner_user_id" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN owner_user_id VARCHAR(64) DEFAULT 'guest'")
                conn.execute("UPDATE webapp_workflows SET owner_user_id = COALESCE(created_by, 'guest')")
            if webapp_cols and "owner_username" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN owner_username VARCHAR(128)")
            if webapp_cols and "is_published" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN is_published BOOLEAN NOT NULL DEFAULT 0")
            if webapp_cols and "published_at" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN published_at DATETIME")
            if webapp_cols and "published_by_user_id" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN published_by_user_id VARCHAR(64)")
            if webapp_cols and "published_by_username" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN published_by_username VARCHAR(128)")
            if webapp_cols and "run_mode" not in webapp_cols:
                conn.execute("ALTER TABLE webapp_workflows ADD COLUMN run_mode VARCHAR(16) NOT NULL DEFAULT '8g'")
            if "submitted_by_user_id" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN submitted_by_user_id VARCHAR(64)")
            if "submitted_by_username" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN submitted_by_username VARCHAR(128)")
            if "submitted_by_permissions" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN submitted_by_permissions JSON")
            if "gpu_core_count" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN gpu_core_count INTEGER")
            if "process_count" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN process_count INTEGER NOT NULL DEFAULT 0")
            if "active_processes" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN active_processes JSON")
            if "comfyui_running" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN comfyui_running BOOLEAN NOT NULL DEFAULT 0")
            if "comfy_queue_task_count" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN comfy_queue_task_count INTEGER NOT NULL DEFAULT 0")
            if "normal_since" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN normal_since DATETIME")
            if "overload_since" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN overload_since DATETIME")
            if "is_normal" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN is_normal BOOLEAN NOT NULL DEFAULT 0")
            if "is_overloaded" not in gpu_cols:
                conn.execute("ALTER TABLE worker_gpus ADD COLUMN is_overloaded BOOLEAN NOT NULL DEFAULT 0")
            heat_exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='worker_webapp_heat'"
            ).fetchone()
            if not heat_exists:
                conn.execute(
                    """
                    CREATE TABLE worker_webapp_heat (
                        id INTEGER PRIMARY KEY,
                        worker_id INTEGER NOT NULL,
                        webapp_id VARCHAR(128) NOT NULL,
                        heat_score FLOAT NOT NULL DEFAULT 0,
                        consecutive_count INTEGER NOT NULL DEFAULT 0,
                        last_run_at DATETIME NULL,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE,
                        CONSTRAINT uq_worker_webapp_heat UNIQUE(worker_id, webapp_id)
                    )
                    """
                )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduling_logs (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER,
                    worker_id INTEGER,
                    webapp_id VARCHAR(128),
                    level VARCHAR(16) NOT NULL DEFAULT 'info',
                    event VARCHAR(64) NOT NULL,
                    decision_reason VARCHAR(255) NOT NULL,
                    detail JSON,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS webapp_workflows (
                    id INTEGER PRIMARY KEY,
                    webapp_id VARCHAR(64) NOT NULL UNIQUE,
                    workflow_json JSON NOT NULL,
                    created_by VARCHAR(64),
                    owner_user_id VARCHAR(64) NOT NULL DEFAULT 'guest',
                    owner_username VARCHAR(128),
                    is_published BOOLEAN NOT NULL DEFAULT 0,
                    published_at DATETIME,
                    published_by_user_id VARCHAR(64),
                    published_by_username VARCHAR(128),
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS webapp_editable_fields (
                    id INTEGER PRIMARY KEY,
                    webapp_id VARCHAR(64) NOT NULL,
                    nodeId VARCHAR(64),
                    nodeName VARCHAR(128),
                    fieldName VARCHAR(128) NOT NULL,
                    fieldType VARCHAR(32) NOT NULL,
                    fieldValue VARCHAR(500),
                    widget_container JSON NOT NULL DEFAULT '{}',
                    default_value JSON,
                    enum_options JSON,
                    description VARCHAR(500),
                    is_editable BOOLEAN NOT NULL DEFAULT 1,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    CONSTRAINT uq_webapp_editable_key UNIQUE(webapp_id, nodeId, fieldName)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS preheat_reports (
                    id INTEGER PRIMARY KEY,
                    plan_id VARCHAR(128) NOT NULL,
                    success BOOLEAN NOT NULL,
                    detail TEXT,
                    reported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            conn.commit()
        db_session_module = importlib.import_module("master.app.db.session")
        db_session_module = importlib.reload(db_session_module)
        cls.db_session_module = db_session_module
        cls.SessionLocal = db_session_module.SessionLocal
        with cls.SessionLocal() as db:
            worker_cols = {row[1] for row in db.execute(text("PRAGMA table_info(workers)")).fetchall()}
            task_cols = {row[1] for row in db.execute(text("PRAGMA table_info(tasks)")).fetchall()}
            webapp_cols = {row[1] for row in db.execute(text("PRAGMA table_info(webapp_workflows)")).fetchall()}
            gpu_cols = {row[1] for row in db.execute(text("PRAGMA table_info(worker_gpus)")).fetchall()}
            if "consecutive_timeout_count" not in worker_cols:
                db.execute(text("ALTER TABLE workers ADD COLUMN consecutive_timeout_count INTEGER NOT NULL DEFAULT 0"))
            if "last_webapp_id" not in worker_cols:
                db.execute(text("ALTER TABLE workers ADD COLUMN last_webapp_id VARCHAR(128)"))
            if "timeout_at" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN timeout_at DATETIME"))
            if "last_progress_at" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN last_progress_at DATETIME"))
            if "schedule_attempt" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN schedule_attempt INTEGER NOT NULL DEFAULT 0"))
            if "webapp_id" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN webapp_id VARCHAR(128)"))
            if "webapp_node_info" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN webapp_node_info JSON"))
            if webapp_cols and "owner_user_id" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN owner_user_id VARCHAR(64) DEFAULT 'guest'"))
                db.execute(text("UPDATE webapp_workflows SET owner_user_id = COALESCE(created_by, 'guest')"))
            if webapp_cols and "owner_username" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN owner_username VARCHAR(128)"))
            if webapp_cols and "is_published" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN is_published BOOLEAN NOT NULL DEFAULT 0"))
            if webapp_cols and "published_at" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN published_at DATETIME"))
            if webapp_cols and "published_by_user_id" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN published_by_user_id VARCHAR(64)"))
            if webapp_cols and "published_by_username" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN published_by_username VARCHAR(128)"))
            if webapp_cols and "run_mode" not in webapp_cols:
                db.execute(text("ALTER TABLE webapp_workflows ADD COLUMN run_mode VARCHAR(16) NOT NULL DEFAULT '8g'"))
            if "submitted_by_user_id" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN submitted_by_user_id VARCHAR(64)"))
            if "submitted_by_username" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN submitted_by_username VARCHAR(128)"))
            if "submitted_by_permissions" not in task_cols:
                db.execute(text("ALTER TABLE tasks ADD COLUMN submitted_by_permissions JSON"))
            if "gpu_core_count" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN gpu_core_count INTEGER"))
            if "process_count" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN process_count INTEGER NOT NULL DEFAULT 0"))
            if "active_processes" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN active_processes JSON"))
            if "comfyui_running" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN comfyui_running BOOLEAN NOT NULL DEFAULT 0"))
            if "comfy_queue_task_count" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN comfy_queue_task_count INTEGER NOT NULL DEFAULT 0"))
            if "normal_since" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN normal_since DATETIME"))
            if "overload_since" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN overload_since DATETIME"))
            if "is_normal" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN is_normal BOOLEAN NOT NULL DEFAULT 0"))
            if "is_overloaded" not in gpu_cols:
                db.execute(text("ALTER TABLE worker_gpus ADD COLUMN is_overloaded BOOLEAN NOT NULL DEFAULT 0"))
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS worker_webapp_heat (
                        id INTEGER PRIMARY KEY,
                        worker_id INTEGER NOT NULL,
                        webapp_id VARCHAR(128) NOT NULL,
                        heat_score FLOAT NOT NULL DEFAULT 0,
                        consecutive_count INTEGER NOT NULL DEFAULT 0,
                        last_run_at DATETIME NULL,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE,
                        CONSTRAINT uq_worker_webapp_heat UNIQUE(worker_id, webapp_id)
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS scheduling_logs (
                        id INTEGER PRIMARY KEY,
                        task_id INTEGER,
                        worker_id INTEGER,
                        webapp_id VARCHAR(128),
                        level VARCHAR(16) NOT NULL DEFAULT 'info',
                        event VARCHAR(64) NOT NULL,
                        decision_reason VARCHAR(255) NOT NULL,
                        detail JSON,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS webapp_workflows (
                        id INTEGER PRIMARY KEY,
                        webapp_id VARCHAR(64) NOT NULL UNIQUE,
                        workflow_json JSON NOT NULL,
                        created_by VARCHAR(64),
                        owner_user_id VARCHAR(64) NOT NULL DEFAULT 'guest',
                        owner_username VARCHAR(128),
                        is_published BOOLEAN NOT NULL DEFAULT 0,
                        published_at DATETIME,
                        published_by_user_id VARCHAR(64),
                        published_by_username VARCHAR(128),
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS webapp_editable_fields (
                        id INTEGER PRIMARY KEY,
                        webapp_id VARCHAR(64) NOT NULL,
                        nodeId VARCHAR(64),
                        nodeName VARCHAR(128),
                        fieldName VARCHAR(128) NOT NULL,
                        fieldType VARCHAR(32) NOT NULL,
                        fieldValue VARCHAR(500),
                        widget_container JSON NOT NULL DEFAULT '{}',
                        default_value JSON,
                        enum_options JSON,
                        description VARCHAR(500),
                        is_editable BOOLEAN NOT NULL DEFAULT 1,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_webapp_editable_key UNIQUE(webapp_id, nodeId, fieldName)
                    )
                    """
                )
            )
            db.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS preheat_reports (
                        id INTEGER PRIMARY KEY,
                        plan_id VARCHAR(128) NOT NULL,
                        success BOOLEAN NOT NULL,
                        detail TEXT,
                        reported_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            db.commit()
        main_module = importlib.import_module("master.app.main")
        cls.main_module = importlib.reload(main_module)
        cls.app = cls.main_module.create_app()
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls.worker_headers = {"x-worker-token": get_settings().security.WORKER_TOKEN}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        cls.db_session_module.engine.dispose()
        shutil.rmtree(cls._tmpdir_path, ignore_errors=True)
        get_settings.cache_clear()

    def setUp(self) -> None:
        with self.db_session_module.SessionLocal() as db:
            db.execute(text("DELETE FROM worker_gpus"))
            heat_exists = db.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='worker_webapp_heat'")
            ).fetchone()
            if heat_exists:
                db.execute(text("DELETE FROM worker_webapp_heat"))
            db.execute(text("DELETE FROM scheduling_logs"))
            db.execute(text("DELETE FROM webapp_editable_fields"))
            db.execute(text("DELETE FROM webapp_workflows"))
            db.execute(text("DELETE FROM tasks"))
            db.execute(text("DELETE FROM tasks_archive"))
            db.execute(text("DELETE FROM worker_model_cache"))
            db.execute(text("DELETE FROM preheat_reports"))
            db.execute(text("DELETE FROM workers"))
            db.execute(text("DELETE FROM sqlite_sequence"))
            db.commit()

    def _user_headers(
        self,
        user_id: str,
        username: str,
        permissions: list[str] | None = None,
        user_role: str = "user",
        roles: list[str] | None = None,
    ) -> dict[str, str]:
        return {
            "x-user-id": user_id,
            "x-user-name": username,
            "x-user-role": user_role,
            "x-user-token": "",
            "x-user-permissions": ",".join(permissions or []),
            "x-user-roles": ",".join(roles or []),
        }

    def _login_webapp_user(
        self,
        user_id: str,
        username: str,
        user_role: str = "user",
        permissions: list[str] | None = None,
        roles: list[str] | None = None,
    ) -> None:
        self.client.cookies.clear()
        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={
                "user_id": user_id,
                "username": username,
                "password": "comfy_master",
                "user_role": user_role,
                "user_token": "",
                "roles": roles or [],
                "permissions": permissions or [],
            },
        )
        self.assertEqual(login_resp.status_code, 200)
        cookie = SimpleCookie()
        for item in login_resp.headers.get_list("set-cookie"):
            cookie.load(item)
        session_cookie = cookie.get("COMFY_MASTER_SESSION")
        self.assertIsNotNone(session_cookie)
        self.client.cookies.set("COMFY_MASTER_SESSION", session_cookie.value)

    def test_task_submit_is_idempotent(self):
        """验证任务提交幂等：同 client_request_id 重复提交应返回同一 task_id。"""
        payload = {"client_request_id": "req-1", "priority": 1, "workflow_json": {"nodes": [{"id": 1}]}}
        resp1 = self.client.post("/api/v1/task", json=payload)
        resp2 = self.client.post("/api/v1/task", json=payload)
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp2.status_code, 200)
        task_id_1 = resp1.json()["data"]["task_id"]
        task_id_2 = resp2.json()["data"]["task_id"]
        self.assertEqual(task_id_1, task_id_2)
        self.assertEqual(resp2.json()["message"], "idempotent replay")

    def test_create_webapp_and_extract_editable_fields(self):
        """验证创建 WebApp 接口可复用映射重建逻辑并返回可编辑字段。"""
        create_payload = {
            "name": "Portrait V1",
            "webapp_id": "wa-stage-d-create-1",
            "created_by": "tester",
            "workflow_json": {
                "nodes": [
                    {
                        "id": 1,
                        "type": "PromptNode",
                        "inputs": {"prompt": "hello world"},
                    }
                ]
            },
        }
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create"])
        create_resp = self.client.post("/api/v1/webapp", json=create_payload, headers=headers)
        self.assertEqual(create_resp.status_code, 200)
        create_data = create_resp.json()["data"]
        self.assertEqual(create_data["webapp_id"], "wa-stage-d-create-1")
        self.assertEqual(create_data["editable_field_count"], 1)
        get_resp = self.client.get("/api/v1/webapp/wa-stage-d-create-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        node_info_list = get_resp.json()["data"]["nodeInfoList"]
        self.assertEqual(len(node_info_list), 1)
        self.assertEqual(node_info_list[0]["nodeId"], "1")
        self.assertEqual(node_info_list[0]["fieldName"], "prompt")
        self.assertFalse(node_info_list[0]["selected"])

    def test_webapp_created_and_updated_at_use_utc8(self):
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create"])
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "UTC8 Webapp",
                "webapp_id": "wa-utc8-created-at-1",
                "workflow_json": {"nodes": [{"id": 1, "type": "PromptNode", "inputs": {"prompt": "utc8"}}]},
            },
            headers=headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        get_resp = self.client.get("/api/v1/webapp/wa-utc8-created-at-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        payload = get_resp.json()["data"]
        created_at = datetime.fromisoformat(payload["created_at"])
        updated_at = datetime.fromisoformat(payload["updated_at"])
        self.assertEqual(created_at.utcoffset(), timedelta(hours=8))
        self.assertEqual(updated_at.utcoffset(), timedelta(hours=8))
        self.assertLess(abs((created_at - now_utc8()).total_seconds()), 10)
        self.assertLess(abs((updated_at - now_utc8()).total_seconds()), 10)

    def test_get_webapp_falls_back_to_extended_mapper_when_stored_fields_missing(self):
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create"])
        create_payload = {
            "name": "Mask Editor",
            "webapp_id": "wa-stage-d-fallback-1",
            "workflow_json": {
                "nodes": [
                    {
                        "id": 7,
                        "type": "UnknownMaskNode",
                        "inputs": [
                            {"name": "ignored_input", "type": "STRING", "widget": {"name": "mask_prompt"}},
                            {"name": "strength", "type": "FLOAT", "widget": True},
                        ],
                        "widgets_values": ["mask-default", 0.35],
                    }
                ]
            },
        }
        create_resp = self.client.post("/api/v1/webapp", json=create_payload, headers=headers)
        self.assertEqual(create_resp.status_code, 200)
        with self.db_session_module.SessionLocal() as db:
            db.execute(text("DELETE FROM webapp_editable_fields WHERE webapp_id = 'wa-stage-d-fallback-1'"))
            db.commit()
        get_resp = self.client.get("/api/v1/webapp/wa-stage-d-fallback-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        node_info_list = get_resp.json()["data"]["nodeInfoList"]
        self.assertEqual(len(node_info_list), 2)
        self.assertEqual(node_info_list[0]["nodeId"], "7")
        self.assertEqual(node_info_list[0]["fieldName"], "mask_prompt")
        self.assertEqual(node_info_list[0]["fieldValue"], "mask-default")
        self.assertEqual(node_info_list[1]["fieldName"], "strength")
        self.assertFalse(node_info_list[0]["selected"])
        self.assertFalse(node_info_list[1]["selected"])

    def test_only_upload_fields_are_filtered_out(self):
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create"])
        create_payload = {
            "name": "Filter Upload Fields",
            "webapp_id": "wa-stage-d-filter-1",
            "workflow_json": {
                "nodes": [
                    {
                        "id": 3,
                        "type": "UploadImage",
                        "inputs": [
                            {"name": "image", "type": "IMAGEUPLOAD", "widget": True},
                            {"name": "source", "type": "COMBO", "widget": True},
                        ],
                        "widgets_values": ["example.png", "local"],
                    },
                    {
                        "id": 4,
                        "type": "LoadImage",
                        "inputs": [{"name": "image", "type": "IMAGE", "widget": True}],
                        "widgets_values": ["kept.png"],
                    },
                    {
                        "id": 7,
                        "type": "UnknownMaskNode",
                        "inputs": [{"name": "strength", "type": "FLOAT", "widget": True}],
                        "widgets_values": [0.35],
                    },
                ]
            },
        }
        create_resp = self.client.post("/api/v1/webapp", json=create_payload, headers=headers)
        self.assertEqual(create_resp.status_code, 200)
        self.assertEqual(create_resp.json()["data"]["editable_field_count"], 3)
        get_resp = self.client.get("/api/v1/webapp/wa-stage-d-filter-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        node_info_list = get_resp.json()["data"]["nodeInfoList"]
        field_map = {(item["nodeId"], item["fieldName"]): item for item in node_info_list}
        self.assertEqual(len(field_map), 3)
        self.assertNotIn(("3", "image"), field_map)
        self.assertIn(("3", "source"), field_map)
        self.assertIn(("4", "image"), field_map)
        self.assertIn(("7", "strength"), field_map)
        self.assertEqual(field_map[("4", "image")]["fieldType"], "IMAGE")

    def test_combo_image_field_is_corrected_to_image_from_field_name(self):
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create"])
        create_payload = {
            "name": "Repair Image Field Type",
            "webapp_id": "wa-stage-d-image-type-1",
            "workflow_json": {
                "nodes": [
                    {
                        "id": 4,
                        "type": "LoadImage",
                        "inputs": [
                            {"name": "image", "type": "COMBO", "widget": {"name": "image"}},
                            {"name": "upload", "type": "IMAGEUPLOAD", "widget": {"name": "upload"}},
                        ],
                        "widgets_values": ["kept.png", "image"],
                    }
                ]
            },
        }
        create_resp = self.client.post("/api/v1/webapp", json=create_payload, headers=headers)
        self.assertEqual(create_resp.status_code, 200)
        create_data = create_resp.json()["data"]
        self.assertEqual(create_data["editable_field_count"], 1)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    "UPDATE webapp_editable_fields SET fieldType = 'LIST' "
                    "WHERE webapp_id = 'wa-stage-d-image-type-1' AND nodeId = '4' AND fieldName = 'image'"
                )
            )
            db.commit()
        get_resp = self.client.get("/api/v1/webapp/wa-stage-d-image-type-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        node_info_list = get_resp.json()["data"]["nodeInfoList"]
        self.assertEqual(len(node_info_list), 1)
        self.assertEqual(node_info_list[0]["fieldName"], "image")
        self.assertEqual(node_info_list[0]["fieldType"], "IMAGE")

    def test_update_webapp_persists_selected_node_fields(self):
        headers = self._user_headers("tester", "Tester", permissions=["comfy_master:create", "comfy_master:modify"])
        create_payload = {
            "name": "Mask Editor Save",
            "webapp_id": "wa-stage-d-save-1",
            "workflow_json": {
                "nodes": [
                    {
                        "id": 7,
                        "type": "UnknownMaskNode",
                        "inputs": [
                            {"name": "ignored_input", "type": "STRING", "widget": {"name": "mask_prompt"}},
                            {"name": "strength", "type": "FLOAT", "widget": True},
                        ],
                        "widgets_values": ["mask-default", 0.35],
                    }
                ]
            },
        }
        create_resp = self.client.post("/api/v1/webapp", json=create_payload, headers=headers)
        self.assertEqual(create_resp.status_code, 200)
        initial_get_resp = self.client.get("/api/v1/webapp/wa-stage-d-save-1", headers=headers)
        self.assertEqual(initial_get_resp.status_code, 200)
        initial_map = {
            (item["nodeId"], item["fieldName"]): item for item in initial_get_resp.json()["data"]["nodeInfoList"]
        }
        self.assertFalse(initial_map[("7", "mask_prompt")]["selected"])
        self.assertFalse(initial_map[("7", "strength")]["selected"])
        update_resp = self.client.put(
            "/api/v1/webapp/wa-stage-d-save-1",
            json={
                "nodeInfoList": [
                    {
                        "nodeId": "7",
                        "nodeName": "UnknownMaskNode",
                        "fieldName": "mask_prompt",
                        "fieldType": "STRING",
                        "fieldValue": "saved-mask",
                        "displayName": "掩膜提示词",
                        "description": "保存后的描述",
                        "required": False,
                        "editable": True,
                    }
                ]
            },
            headers=headers,
        )
        self.assertEqual(update_resp.status_code, 200)
        node_info_list = update_resp.json()["data"]["nodeInfoList"]
        self.assertEqual(len(node_info_list), 2)
        selected_map = {(item["nodeId"], item["fieldName"]): item for item in node_info_list}
        self.assertTrue(selected_map[("7", "mask_prompt")]["selected"])
        self.assertEqual(selected_map[("7", "mask_prompt")]["fieldValue"], "saved-mask")
        self.assertEqual(selected_map[("7", "mask_prompt")]["displayName"], "掩膜提示词")
        self.assertEqual(selected_map[("7", "mask_prompt")]["description"], "保存后的描述")
        self.assertFalse(selected_map[("7", "strength")]["selected"])

        get_resp = self.client.get("/api/v1/webapp/wa-stage-d-save-1", headers=headers)
        self.assertEqual(get_resp.status_code, 200)
        reopened_node_info_list = get_resp.json()["data"]["nodeInfoList"]
        self.assertEqual(len(reopened_node_info_list), 2)
        reopened_map = {(item["nodeId"], item["fieldName"]): item for item in reopened_node_info_list}
        self.assertTrue(reopened_map[("7", "mask_prompt")]["selected"])
        self.assertFalse(reopened_map[("7", "strength")]["selected"])

    def test_webapp_isolation_by_user_headers(self):
        payload = {
            "name": "Isolated App",
            "webapp_id": "wa-isolation-1",
            "workflow_json": {"nodes": [{"id": 1, "inputs": {"prompt": "hello"}}]},
        }
        headers_a = self._user_headers("user-a", "A", permissions=["comfy_master:create"])
        headers_b = self._user_headers("user-b", "B", permissions=["comfy_master:create"])
        create_resp = self.client.post("/api/v1/webapp", json=payload, headers=headers_a)
        self.assertEqual(create_resp.status_code, 200)
        get_a = self.client.get("/api/v1/webapp/wa-isolation-1", headers=headers_a)
        self.assertEqual(get_a.status_code, 200)
        get_b = self.client.get("/api/v1/webapp/wa-isolation-1", headers=headers_b)
        self.assertEqual(get_b.status_code, 404)
        list_a = self.client.get("/api/v1/webapps?page=1&page_size=20", headers=headers_a)
        list_b = self.client.get("/api/v1/webapps?page=1&page_size=20", headers=headers_b)
        self.assertEqual(list_a.status_code, 200)
        self.assertEqual(list_b.status_code, 200)
        self.assertEqual(list_a.json()["data"]["total"], 1)
        self.assertEqual(list_b.json()["data"]["total"], 0)

    def test_webapp_batch_delete_only_deletes_owner_rows(self):
        workflow = {"nodes": [{"id": 1, "inputs": {"prompt": "x"}}]}
        headers_a = self._user_headers(
            "user-a",
            "A",
            permissions=["comfy_master:create", "comfy_master:delete"],
        )
        headers_b = self._user_headers("user-b", "B", permissions=["comfy_master:create"])
        self.client.post(
            "/api/v1/webapp",
            json={"name": "A1", "webapp_id": "wa-a-1", "workflow_json": workflow},
            headers=headers_a,
        )
        self.client.post(
            "/api/v1/webapp",
            json={"name": "A2", "webapp_id": "wa-a-2", "workflow_json": workflow},
            headers=headers_a,
        )
        self.client.post(
            "/api/v1/webapp",
            json={"name": "B1", "webapp_id": "wa-b-1", "workflow_json": workflow},
            headers=headers_b,
        )
        batch_resp = self.client.post(
            "/api/v1/webapps/batch-delete",
            json={"webapp_ids": ["wa-a-1", "wa-a-2", "wa-b-1"]},
            headers=headers_a,
        )
        self.assertEqual(batch_resp.status_code, 200)
        self.assertEqual(batch_resp.json()["data"]["requested"], 3)
        self.assertEqual(batch_resp.json()["data"]["deleted"], 2)
        list_a = self.client.get("/api/v1/webapps?page=1&page_size=20", headers=headers_a)
        list_b = self.client.get("/api/v1/webapps?page=1&page_size=20", headers=headers_b)
        self.assertEqual(list_a.json()["data"]["total"], 0)
        self.assertEqual(list_b.json()["data"]["total"], 1)

    def test_webapp_login_and_me_endpoints(self):
        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={
                "user_id": "user-login-1",
                "username": "User One",
                "password": "comfy_master",
                "user_role": "user",
                "user_token": "token-x",
                "permissions": ["comfy_master:create"],
            },
        )
        self.assertEqual(login_resp.status_code, 200)
        login_cookie_headers = login_resp.headers.get_list("set-cookie")
        self.assertTrue(any("COMFY_MASTER_SESSION=" in item for item in login_cookie_headers))
        self.assertTrue(
            any("HttpOnly" in item and "Secure" in item and "SameSite=lax" in item for item in login_cookie_headers)
        )
        cookie = SimpleCookie()
        for item in login_cookie_headers:
            cookie.load(item)
        session_cookie = cookie.get("COMFY_MASTER_SESSION")
        self.assertIsNotNone(session_cookie)
        self.client.cookies.set("COMFY_MASTER_SESSION", session_cookie.value)
        user_payload = login_resp.json()["data"]
        self.assertEqual(user_payload["user_id"], "user-login-1")
        me_resp = self.client.get("/api/v1/auth/me")
        self.assertEqual(me_resp.status_code, 200)
        self.assertEqual(me_resp.json()["data"]["user_id"], "user-login-1")
        self.assertIn("comfy_master:create", me_resp.json()["data"]["permissions"])

    def test_webapp_create_requires_create_permission(self):
        resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "Forbidden", "webapp_id": "wa-forbidden", "workflow_json": {"nodes": [{"id": 1}]}},
            headers=self._user_headers("user-x", "User X"),
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["code"], "AUTH_FORBIDDEN")

    def test_published_webapp_visible_and_executable_with_execute_permission(self):
        owner_headers = self._user_headers(
            "owner-1",
            "Owner",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        runner_headers = self._user_headers(
            "runner-1",
            "Runner",
            permissions=["comfy_master:execute"],
        )
        workflow = {"nodes": [{"id": 1, "type": "PromptNode", "inputs": {"prompt": "hello"}}]}
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-published-run-1",
                "hostname": "host-published-run-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "Pub", "webapp_id": "wa-pub-1", "workflow_json": workflow},
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        select_resp = self.client.put(
            "/api/v1/webapp/wa-pub-1",
            json={
                "nodeInfoList": [
                    {
                        "nodeId": "1",
                        "nodeName": "PromptNode",
                        "fieldName": "prompt",
                        "fieldType": "STRING",
                        "fieldValue": "hello",
                        "displayName": "Prompt",
                        "description": "Prompt",
                        "required": True,
                        "editable": True,
                    }
                ]
            },
            headers=owner_headers,
        )
        self.assertEqual(select_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-pub-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        self.assertTrue(publish_resp.json()["data"]["is_published"])
        list_resp = self.client.get("/api/v1/webapps?page=1&page_size=20&scope=published", headers=runner_headers)
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(list_resp.json()["data"]["total"], 1)
        detail_resp = self.client.get("/api/v1/webapp/wa-pub-1?scope=published", headers=runner_headers)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(len(detail_resp.json()["data"]["nodeInfoList"]), 1)
        self.assertEqual(detail_resp.json()["data"]["nodeInfoList"][0]["fieldName"], "prompt")
        run_resp = self.client.post(
            "/api/v1/webapp/wa-pub-1/task",
            json={
                "client_request_id": "req-published-1",
                "priority": 5,
                "nodeInfoList": [{"nodeId": "1", "fieldName": "prompt", "fieldType": "string", "fieldValue": "world"}],
            },
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    "SELECT submitted_by_user_id, submitted_by_username "
                    "FROM tasks WHERE client_request_id = 'req-published-1'"
                )
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "runner-1")

    def test_webapp_task_persists_required_vram_from_run_mode(self):
        owner_headers = self._user_headers(
            "owner-vram-1",
            "Owner VRAM",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-vram-1",
            "Runner VRAM",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-submit-1",
                "hostname": "host-vram-submit-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-VRAM-Submit",
                        "total_memory_mb": 32768,
                        "used_memory_mb": 2048,
                        "utilization_percent": 0,
                        "temperature_c": 41,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={"worker_id": "worker-health-scan-1", "status": "online"},
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-inline-image-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "VRAM App",
                "webapp_id": "wa-vram-1",
                "workflow_json": {"nodes": [{"id": 11, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "24g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-vram-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-vram-1/task",
            json={"client_request_id": "req-vram-1", "priority": 3, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT required_vram_mb, estimated_vram_mb, vram_estimate_source
                    FROM tasks
                    WHERE client_request_id = 'req-vram-1'
                    """
                )
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(int(row.required_vram_mb), 24576)
        self.assertEqual(int(row.estimated_vram_mb), 24576)
        self.assertEqual(str(row.vram_estimate_source), "user_override")

    def test_worker_poll_assigns_webapp_task_to_worker_with_enough_vram(self):
        owner_headers = self._user_headers(
            "owner-vram-2",
            "Owner VRAM 2",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-vram-2",
            "Runner VRAM 2",
            permissions=["comfy_master:execute"],
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-small",
                "hostname": "host-vram-small",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Small",
                        "total_memory_mb": 8192,
                        "used_memory_mb": 1024,
                        "utilization_percent": 0,
                        "temperature_c": 44,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-large",
                "hostname": "host-vram-large",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Large",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 2048,
                        "utilization_percent": 0,
                        "temperature_c": 42,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-vram-large",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Dispatch VRAM App",
                "webapp_id": "wa-vram-dispatch-1",
                "workflow_json": {"nodes": [{"id": 12, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "16g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-vram-dispatch-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-vram-dispatch-1/task",
            json={"client_request_id": "req-vram-dispatch-1", "priority": 10, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        small_poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-vram-small"},
            headers=self.worker_headers,
        )
        self.assertEqual(small_poll.status_code, 200)
        self.assertEqual(small_poll.json()["data"]["code"], "NO_TASK")
        large_poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-vram-large"},
            headers=self.worker_headers,
        )
        self.assertEqual(large_poll.status_code, 200)
        self.assertEqual(large_poll.json()["data"]["code"], "OK")
        self.assertEqual(large_poll.json()["data"]["task"]["task_id"], run_resp.json()["data"]["task_id"])

    def test_worker_poll_assigns_task_when_gpu_state_is_normal(self):
        owner_headers = self._user_headers(
            "owner-vram-normal-1",
            "Owner VRAM Normal",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-vram-normal-1",
            "Runner VRAM Normal",
            permissions=["comfy_master:execute"],
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-normal-small",
                "hostname": "host-vram-normal-small",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Normal-Small",
                        "total_memory_mb": 8192,
                        "used_memory_mb": 128,
                        "utilization_percent": 5,
                        "temperature_c": 43,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-normal-large",
                "hostname": "host-vram-normal-large",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Normal-Large",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 1024,
                        "utilization_percent": 20,
                        "temperature_c": 46,
                        "process_count": 2,
                        "processes": [
                            {
                                "pid": 7001,
                                "process_name": "python.exe",
                                "used_memory_mb": 512,
                                "type": "compute",
                            }
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-vram-normal-large",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Dispatch Normal GPU App",
                "webapp_id": "wa-vram-normal-1",
                "workflow_json": {"nodes": [{"id": 14, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "16g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-vram-normal-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-vram-normal-1/task",
            json={"client_request_id": "req-vram-normal-1", "priority": 8, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        small_poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-vram-normal-small"},
            headers=self.worker_headers,
        )
        self.assertEqual(small_poll.status_code, 200)
        self.assertEqual(small_poll.json()["data"]["code"], "NO_TASK")
        large_poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-vram-normal-large"},
            headers=self.worker_headers,
        )
        self.assertEqual(large_poll.status_code, 200)
        self.assertEqual(large_poll.json()["data"]["code"], "OK")
        self.assertEqual(large_poll.json()["data"]["task"]["task_id"], run_resp.json()["data"]["task_id"])

    def test_webapp_task_submit_accepts_and_waits_until_gpu_normal(self):
        owner_headers = self._user_headers(
            "owner-vram-submit-1",
            "Owner VRAM Submit",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-vram-submit-1",
            "Runner VRAM Submit",
            permissions=["comfy_master:execute"],
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-vram-submit-1",
                "hostname": "host-vram-submit-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Submit",
                        "total_memory_mb": 12288,
                        "used_memory_mb": 256,
                        "utilization_percent": 20,
                        "temperature_c": 44,
                        "process_count": 1,
                        "processes": [
                            {"pid": 7101, "process_name": "python.exe", "used_memory_mb": 256, "type": "compute"}
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Dispatch Normal Submit App",
                "webapp_id": "wa-vram-submit-1",
                "workflow_json": {"nodes": [{"id": 15, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-vram-submit-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        queued = self.client.post(
            "/api/v1/webapp/wa-vram-submit-1/task",
            json={"client_request_id": "req-vram-submit-reject-1", "priority": 8, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(queued.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT status FROM tasks WHERE id = :task_id"),
                {"task_id": int(queued.json()["data"]["task_id"])},
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(str(row.status), "pending")
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-vram-submit-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-vram-submit-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        self.assertEqual(poll.json()["data"]["task"]["task_id"], queued.json()["data"]["task_id"])

    def test_published_webapp_requires_execute_permission(self):
        owner_headers = self._user_headers(
            "owner-2",
            "Owner 2",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        viewer_headers = self._user_headers("viewer-1", "Viewer 1")
        workflow = {"nodes": [{"id": 2, "type": "PromptNode", "inputs": {"prompt": "visible"}}]}
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "Visible", "webapp_id": "wa-visible-1", "workflow_json": workflow},
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-visible-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)

        list_resp = self.client.get("/api/v1/webapps?page=1&page_size=20&scope=published", headers=viewer_headers)
        self.assertEqual(list_resp.status_code, 403)
        self.assertEqual(list_resp.json()["code"], "AUTH_FORBIDDEN")

        detail_resp = self.client.get("/api/v1/webapp/wa-visible-1?scope=published", headers=viewer_headers)
        self.assertEqual(detail_resp.status_code, 403)
        self.assertEqual(detail_resp.json()["code"], "AUTH_FORBIDDEN")

        run_resp = self.client.post(
            "/api/v1/webapp/wa-visible-1/task",
            json={"client_request_id": "req-visible-no-exec", "priority": 1, "nodeInfoList": []},
            headers=viewer_headers,
        )
        self.assertEqual(run_resp.status_code, 403)

    def test_admin_cannot_mutate_other_users_published_webapp(self):
        owner_headers = self._user_headers(
            "owner-3",
            "Owner 3",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        admin_headers = self._user_headers(
            "admin-1",
            "Admin 1",
            permissions=["comfy_master:modify", "comfy_master:delete"],
            user_role="admin",
        )
        workflow = {"nodes": [{"id": 3, "type": "PromptNode", "inputs": {"prompt": "protected"}}]}
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "Protected", "webapp_id": "wa-protected-1", "workflow_json": workflow},
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-protected-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)

        update_resp = self.client.put(
            "/api/v1/webapp/wa-protected-1",
            json={"name": "Protected Updated"},
            headers=admin_headers,
        )
        self.assertEqual(update_resp.status_code, 403)
        self.assertEqual(update_resp.json()["code"], "AUTH_FORBIDDEN")

        unpublish_resp = self.client.post("/api/v1/webapp/wa-protected-1/unpublish", headers=admin_headers)
        self.assertEqual(unpublish_resp.status_code, 403)
        self.assertEqual(unpublish_resp.json()["code"], "AUTH_FORBIDDEN")

        delete_resp = self.client.delete("/api/v1/webapp/wa-protected-1", headers=admin_headers)
        self.assertEqual(delete_resp.status_code, 403)
        self.assertEqual(delete_resp.json()["code"], "AUTH_FORBIDDEN")

    def test_admin_can_view_but_cannot_mutate_other_users_unpublished_webapp(self):
        owner_headers = self._user_headers(
            "owner-4",
            "Owner 4",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        admin_headers = self._user_headers(
            "admin-2",
            "Admin 2",
            permissions=["comfy_master:modify", "comfy_master:delete"],
            user_role="admin",
        )
        workflow = {"nodes": [{"id": 4, "type": "PromptNode", "inputs": {"prompt": "draft"}}]}
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "Draft", "webapp_id": "wa-draft-protected-1", "workflow_json": workflow},
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)

        list_resp = self.client.get("/api/v1/webapps?page=1&page_size=20&scope=all", headers=admin_headers)
        self.assertEqual(list_resp.status_code, 200)
        self.assertTrue(
            any(item["webapp_id"] == "wa-draft-protected-1" for item in list_resp.json()["data"]["items"])
        )

        detail_resp = self.client.get("/api/v1/webapp/wa-draft-protected-1?scope=all", headers=admin_headers)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertFalse(detail_resp.json()["data"]["is_published"])

        update_resp = self.client.put(
            "/api/v1/webapp/wa-draft-protected-1",
            json={"name": "Draft Updated"},
            headers=admin_headers,
        )
        self.assertEqual(update_resp.status_code, 403)
        self.assertEqual(update_resp.json()["code"], "AUTH_FORBIDDEN")

        publish_resp = self.client.post("/api/v1/webapp/wa-draft-protected-1/publish", headers=admin_headers)
        self.assertEqual(publish_resp.status_code, 403)
        self.assertEqual(publish_resp.json()["code"], "AUTH_FORBIDDEN")

        delete_resp = self.client.delete("/api/v1/webapp/wa-draft-protected-1", headers=admin_headers)
        self.assertEqual(delete_resp.status_code, 403)
        self.assertEqual(delete_resp.json()["code"], "AUTH_FORBIDDEN")

    def test_webapp_task_inlines_uploaded_image_file_content(self):
        headers = self._user_headers(
            "tester",
            "Tester",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish", "comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-inline-image-1",
                "hostname": "host-inline-image-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Inline-Image",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 1024,
                        "utilization_percent": 0,
                        "temperature_c": 39,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-last-webapp-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Image Webapp",
                "webapp_id": "wa-inline-image-1",
                "workflow_json": {
                    "nodes": [
                        {
                            "id": 4,
                            "type": "LoadImage",
                            "inputs": [
                                {"name": "image", "type": "COMBO", "widget": {"name": "image"}},
                                {"name": "upload", "type": "IMAGEUPLOAD", "widget": {"name": "upload"}},
                            ],
                            "widgets_values": ["kept.png", "image"],
                        }
                    ]
                },
            },
            headers=headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-inline-image-1/publish", headers=headers)
        self.assertEqual(publish_resp.status_code, 200)
        upload_resp = self.client.post(
            "/api/v1/resource/upload",
            files={"file": ("source.png", b"stage-d-inline-image", "image/png")},
        )
        self.assertEqual(upload_resp.status_code, 200)
        file_name = upload_resp.json()["data"]["fileName"]
        run_resp = self.client.post(
            "/api/v1/webapp/wa-inline-image-1/task",
            json={
                "client_request_id": "req-inline-image-1",
                "priority": 3,
                "nodeInfoList": [
                    {
                        "nodeId": "4",
                        "fieldName": "image",
                        "fieldType": "IMAGE",
                        "fieldValue": file_name,
                        "originalFilename": "source.png",
                    }
                ],
            },
            headers=headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT webapp_node_info FROM tasks WHERE client_request_id = 'req-inline-image-1'")
            ).fetchone()
        self.assertIsNotNone(row)
        payload = row[0]
        if isinstance(payload, str):
            payload = json.loads(payload)
        self.assertIsInstance(payload, list)
        self.assertEqual(payload[0]["fieldType"], "IMAGE")
        self.assertEqual(payload[0]["originalFilename"], "source.png")
        self.assertTrue(payload[0]["fileContent"])

    def test_worker_register_and_poll_assigns_task(self):
        """验证 Worker 注册后可拉取任务，且在并发上限下二次 poll 不再拿到任务。"""
        register_payload = {
            "worker_id": "worker-a",
            "hostname": "host-a",
            "ip": "127.0.0.1",
            "max_concurrency": 1,
            "gpus": [],
        }
        reg = self.client.post("/internal/v1/worker/register", json=register_payload, headers=self.worker_headers)
        self.assertEqual(reg.status_code, 200)
        submit_payload = {"client_request_id": "req-2", "priority": 10, "workflow_json": {"nodes": [{"id": 2}]}}
        submit = self.client.post("/api/v1/task", json=submit_payload)
        self.assertEqual(submit.status_code, 200)
        submitted_id = submit.json()["data"]["task_id"]
        poll = self.client.post("/internal/v1/worker/poll", json={"worker_id": "worker-a"}, headers=self.worker_headers)
        self.assertEqual(poll.status_code, 200)
        polled_task = poll.json()["data"]["task"]
        self.assertIsNotNone(polled_task)
        self.assertEqual(polled_task["task_id"], submitted_id)
        poll2 = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-a"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll2.status_code, 200)
        self.assertIsNone(poll2.json()["data"]["task"])

    def test_worker_heartbeat_pushes_task_dispatch(self):
        """验证心跳响应会下发待执行任务，无需额外 poll。"""
        register_payload = {
            "worker_id": "worker-hb-dispatch-1",
            "hostname": "host-hb-dispatch-1",
            "ip": "127.0.0.1",
            "max_concurrency": 1,
            "gpus": [],
        }
        reg = self.client.post("/internal/v1/worker/register", json=register_payload, headers=self.worker_headers)
        self.assertEqual(reg.status_code, 200)
        submit_payload = {
            "client_request_id": "req-hb-dispatch-1",
            "priority": 9,
            "workflow_json": {"nodes": [{"id": 222}]},
        }
        submit = self.client.post("/api/v1/task", json=submit_payload)
        self.assertEqual(submit.status_code, 200)
        submitted_id = submit.json()["data"]["task_id"]
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-hb-dispatch-1",
                "status": "online",
                "pinned_bytes": 0,
                "pinned_ratio": 0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        payload = hb.json()["data"]
        self.assertIn("dispatch", payload)
        self.assertEqual(payload["dispatch"]["code"], "OK")
        self.assertEqual(payload["dispatch"]["task"]["task_id"], submitted_id)
        poll2 = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-hb-dispatch-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll2.status_code, 200)
        self.assertIsNone(poll2.json()["data"]["task"])

    def test_worker_cache_full_blocks_new_assignment(self):
        """验证心跳上报缓存压力后，Worker 会拒绝新任务并返回 CACHE_FULL_PINNED。"""
        register_payload = {
            "worker_id": "worker-cache-1",
            "hostname": "host-cache-1",
            "ip": "127.0.0.1",
            "max_concurrency": 1,
            "gpus": [],
        }
        reg = self.client.post("/internal/v1/worker/register", json=register_payload, headers=self.worker_headers)
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-cache-1", "priority": 10, "workflow_json": {"nodes": [{"id": 20}]}},
        )
        self.assertEqual(submit.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-cache-1",
                "pinned_bytes": 1024 * 1024 * 1024,
                "pinned_ratio": 0.95,
                "cache_full": True,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        self.assertEqual(hb.json()["data"]["status"], "cache_blocked")
        self.assertEqual(hb.json()["data"]["cache_metrics"]["threshold_triggered"], True)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-cache-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "CACHE_FULL_PINNED")
        self.assertIsNone(poll.json()["data"]["task"])

    def test_worker_heartbeat_updates_gpu_metrics(self):
        """验证 heartbeat 可更新 worker_gpus 表中的 GPU 采样信息。"""
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-gpu-1",
                "hostname": "host-gpu-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-A",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 1024,
                        "utilization_percent": 10,
                        "temperature_c": 45,
                        "gpu_core_count": 80,
                        "process_count": 1,
                        "processes": [
                            {
                                "pid": 1234,
                                "process_name": "python.exe",
                                "used_memory_mb": 512,
                                "type": "compute",
                            }
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-gpu-1",
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-A",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 4096,
                        "utilization_percent": 70,
                        "temperature_c": 66,
                        "gpu_core_count": 84,
                        "process_count": 2,
                        "processes": [
                            {"pid": 2234, "process_name": "python.exe", "used_memory_mb": 768, "type": "compute"},
                            {"pid": 2235, "process_name": "chrome.exe", "used_memory_mb": 256, "type": "graphics"},
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT g.total_memory_mb, g.used_memory_mb, g.utilization_percent, g.temperature_c,
                           g.gpu_core_count, g.process_count, g.active_processes
                    FROM worker_gpus g
                    JOIN workers w ON w.id = g.worker_id
                    WHERE w.worker_id = :worker_id AND g.gpu_index = 0
                    """
                ),
                {"worker_id": "worker-gpu-1"},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(int(row.total_memory_mb), 24576)
            self.assertEqual(int(row.used_memory_mb), 4096)
            self.assertEqual(int(row.utilization_percent), 70)
            self.assertEqual(int(row.temperature_c), 66)
            self.assertEqual(int(row.gpu_core_count), 84)
            self.assertEqual(int(row.process_count), 2)
            processes = (
                json.loads(row.active_processes)
                if isinstance(row.active_processes, str)
                else row.active_processes
            )
            self.assertEqual(len(processes), 2)
            self.assertEqual(processes[0]["pid"], 2234)
            self.assertEqual(processes[1]["type"], "graphics")

    def test_worker_heartbeat_updates_model_cache_items(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-cache-state-1",
                "hostname": "host-cache-state-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-cache-state-1",
                "model_cache_items": [
                    {
                        "model_key": "models/flux1.safetensors",
                        "status": "ready",
                        "ref_count": 1,
                        "pin": True,
                        "size_bytes": 123456,
                        "last_access_at": "2026-03-23T10:00:00Z",
                        "source": "heartbeat",
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT c.status, c.ref_count, c.pin, c.size_bytes, c.last_access_at, c.source
                    FROM worker_model_cache c
                    JOIN workers w ON w.id = c.worker_id
                    WHERE w.worker_id = :worker_id AND c.model_key = :model_key
                    """
                ),
                {"worker_id": "worker-cache-state-1", "model_key": "models/flux1.safetensors"},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(str(row.status), "ready")
            self.assertEqual(int(row.ref_count), 1)
            self.assertEqual(int(row.pin), 1)
            self.assertEqual(int(row.size_bytes), 123456)
            self.assertIsNotNone(row.last_access_at)
            self.assertEqual(str(row.source), "heartbeat")

    def test_worker_gpu_state_push_drops_stale_message(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-gpu-push-1",
                "hostname": "host-gpu-push-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        fresh = self.client.post(
            "/internal/v1/worker/gpu-state/push",
            json={
                "worker_id": "worker-gpu-push-1",
                "status": "online",
                "gpu_state_version": 2,
                "gpu_state_timestamp": isoformat_utc8(now_utc8()),
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Push",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 2048,
                        "utilization_percent": 20,
                        "temperature_c": 45,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
                "model_cache_items": [],
                "pinned_bytes": 0,
                "pinned_ratio": 0.0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(fresh.status_code, 200)
        self.assertTrue(bool(fresh.json()["data"]["accepted"]))
        stale = self.client.post(
            "/internal/v1/worker/gpu-state/push",
            json={
                "worker_id": "worker-gpu-push-1",
                "status": "online",
                "gpu_state_version": 1,
                "gpu_state_timestamp": isoformat_utc8(now_utc8() - timedelta(minutes=10)),
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Push",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 4096,
                        "utilization_percent": 85,
                        "temperature_c": 71,
                        "process_count": 1,
                        "processes": [{"pid": 8899, "process_name": "python.exe", "used_memory_mb": 1024}],
                    }
                ],
                "model_cache_items": [],
                "pinned_bytes": 0,
                "pinned_ratio": 0.0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(stale.status_code, 200)
        self.assertFalse(bool(stale.json()["data"]["accepted"]))
        metrics = self.client.get("/internal/v1/worker/gpu-sync/metrics", headers=self.worker_headers)
        self.assertEqual(metrics.status_code, 200)
        payload = metrics.json()["data"]
        self.assertGreaterEqual(int(payload.get("dropped_stale_total", 0)), 1)
        self.assertIn("push_success_rate", payload)

    def test_worker_gpu_state_push_accepts_version_reset_with_newer_timestamp(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-gpu-version-reset-1",
                "hostname": "host-gpu-version-reset-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        first_push = self.client.post(
            "/internal/v1/worker/gpu-state/push",
            json={
                "worker_id": "worker-gpu-version-reset-1",
                "status": "online",
                "gpu_state_version": 9,
                "gpu_state_timestamp": isoformat_utc8(now_utc8()),
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Version-Reset",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 20,
                        "temperature_c": 45,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
                "model_cache_items": [],
                "pinned_bytes": 0,
                "pinned_ratio": 0.0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(first_push.status_code, 200)
        self.assertTrue(bool(first_push.json()["data"]["accepted"]))
        reset_push = self.client.post(
            "/internal/v1/worker/gpu-state/push",
            json={
                "worker_id": "worker-gpu-version-reset-1",
                "status": "online",
                "gpu_state_version": 1,
                "gpu_state_timestamp": isoformat_utc8(now_utc8() + timedelta(seconds=1)),
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Version-Reset",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 2048,
                        "utilization_percent": 30,
                        "temperature_c": 47,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
                "model_cache_items": [],
                "pinned_bytes": 0,
                "pinned_ratio": 0.0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reset_push.status_code, 200)
        self.assertTrue(bool(reset_push.json()["data"]["accepted"]))

    def test_worker_poll_reconfirm_rejects_stale_gpu_state(self):
        owner_headers = self._user_headers(
            "owner-reconfirm-1",
            "Owner Reconfirm",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-reconfirm-1",
            "Runner Reconfirm",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-reconfirm-1",
                "hostname": "host-reconfirm-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "temperature_c": 43,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-reconfirm-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Reconfirm App",
                "webapp_id": "wa-reconfirm-1",
                "workflow_json": {"nodes": [{"id": 15, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-reconfirm-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-reconfirm-1/task",
            json={"client_request_id": "req-reconfirm-1", "priority": 10, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        stale_heartbeat = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-reconfirm-1",
                "status": "online",
                "gpu_state_version": 1,
                "gpu_state_timestamp": isoformat_utc8(now_utc8() - timedelta(seconds=30)),
                "gpu_state_signature": "reconfirm-stale",
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "temperature_c": 43,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(stale_heartbeat.status_code, 200)
        confirmed, reason = _gpu_sync_processor.confirm_worker_gpu("worker-reconfirm-1", 8192)
        self.assertFalse(confirmed)
        self.assertEqual(reason, "gpu_state_stale")
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-reconfirm-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertIn(poll.json()["data"]["code"], {"NO_TASK", "GPU_RECONFIRM_FAILED"})

    def test_scheduler_overview_contains_gpu_sync_metrics_summary(self):
        with _gpu_sync_processor._index_lock:
            _gpu_sync_processor._state_index.clear()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        summary = overview.json()["data"]["summary"]
        self.assertIn("gpu_sync_metrics", summary)
        metrics = summary["gpu_sync_metrics"]
        self.assertIn("queue_depth", metrics)
        self.assertIn("push_success_rate", metrics)
        self.assertIn("scheduler_health_metrics", summary)
        health_metrics = summary["scheduler_health_metrics"]
        self.assertIn("queue_wait_p99_seconds", health_metrics)
        self.assertIn("idle_worker_unassigned_duration_seconds", health_metrics)
        self.assertIn("dispatch_failure_rate", health_metrics)

    def test_poll_dispatch_bypasses_reconfirm_when_db_gpu_is_dispatchable(self):
        owner_headers = self._user_headers(
            "owner-reconfirm-bypass-1",
            "Owner Reconfirm Bypass",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-reconfirm-bypass-1",
            "Runner Reconfirm Bypass",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-reconfirm-bypass-1",
                "hostname": "host-reconfirm-bypass-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm-Bypass",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "temperature_c": 43,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-reconfirm-bypass-1",
                    "normal_since": now_utc8() - timedelta(seconds=20),
                    "is_normal": True,
                },
            )
            db.commit()
        with _gpu_sync_processor._index_lock:
            _gpu_sync_processor._state_index["worker-reconfirm-bypass-1"] = {
                "gpu_state_version": 1,
                "gpu_state_timestamp": now_utc8(),
                "gpu_state_signature": "force-not-eligible",
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm-Bypass",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "is_normal": False,
                    }
                ],
                "status": "online",
                "source": "test",
                "updated_at": now_utc8(),
            }
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Reconfirm Bypass App",
                "webapp_id": "wa-reconfirm-bypass-1",
                "workflow_json": {"nodes": [{"id": 156, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-reconfirm-bypass-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-reconfirm-bypass-1/task",
            json={"client_request_id": "req-reconfirm-bypass-1", "priority": 10, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-reconfirm-bypass-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        self.assertEqual(poll.json()["data"]["task"]["task_id"], run_resp.json()["data"]["task_id"])

    def test_poll_dispatch_bypasses_reconfirm_when_realtime_gpu_state_stale_but_db_dispatchable(self):
        owner_headers = self._user_headers(
            "owner-reconfirm-stale-bypass-1",
            "Owner Reconfirm Stale Bypass",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-reconfirm-stale-bypass-1",
            "Runner Reconfirm Stale Bypass",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-reconfirm-stale-bypass-1",
                "hostname": "host-reconfirm-stale-bypass-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm-Stale-Bypass",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "temperature_c": 43,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-reconfirm-stale-bypass-1",
                    "normal_since": now_utc8() - timedelta(seconds=20),
                    "is_normal": True,
                },
            )
            db.commit()
        with _gpu_sync_processor._index_lock:
            _gpu_sync_processor._state_index["worker-reconfirm-stale-bypass-1"] = {
                "gpu_state_version": 2,
                "gpu_state_timestamp": isoformat_utc8(now_utc8() - timedelta(seconds=60)),
                "gpu_state_signature": "force-stale",
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Reconfirm-Stale-Bypass",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 512,
                        "utilization_percent": 10,
                        "is_normal": True,
                    }
                ],
                "status": "online",
                "source": "test",
                "updated_at": now_utc8(),
            }
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Reconfirm Stale Bypass App",
                "webapp_id": "wa-reconfirm-stale-bypass-1",
                "workflow_json": {"nodes": [{"id": 157, "type": "PromptNode", "inputs": {"prompt": "hello"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-reconfirm-stale-bypass-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-reconfirm-stale-bypass-1/task",
            json={"client_request_id": "req-reconfirm-stale-bypass-1", "priority": 10, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-reconfirm-stale-bypass-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        self.assertEqual(poll.json()["data"]["task"]["task_id"], run_resp.json()["data"]["task_id"])

    def test_scheduler_overview_marks_online_worker_offline_when_heartbeat_timeout(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-overview-timeout-1",
                "hostname": "host-overview-timeout-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        timeout_sec = int(get_settings().api.WORKER_HEARTBEAT_TIMEOUT_SEC)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE workers
                    SET status = 'online',
                        last_heartbeat = :last_heartbeat
                    WHERE worker_id = :worker_id
                    """
                ),
                {
                    "worker_id": "worker-overview-timeout-1",
                    "last_heartbeat": now_utc8() - timedelta(seconds=timeout_sec + 5),
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-overview-timeout-1"
        )
        self.assertEqual(worker.get("status"), "offline")

    def test_mark_timeout_offline_updates_worker_status_in_db_when_heartbeat_timeout(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-timeout-db-offline-1",
                "hostname": "host-timeout-db-offline-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        timeout_sec = int(get_settings().api.WORKER_HEARTBEAT_TIMEOUT_SEC)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE workers
                    SET status = 'online',
                        last_heartbeat = :last_heartbeat,
                        consecutive_timeout_count = 0
                    WHERE worker_id = :worker_id
                    """
                ),
                {
                    "worker_id": "worker-timeout-db-offline-1",
                    "last_heartbeat": now_utc8() - timedelta(seconds=timeout_sec + 5),
                },
            )
            db.commit()
            repo = WorkerRepository(db)
            repo.mark_timeout_offline(timeout_sec=timeout_sec, consecutive_n=99)
            row = db.execute(
                text(
                    """
                    SELECT status, consecutive_timeout_count
                    FROM workers
                    WHERE worker_id = :worker_id
                    """
                ),
                {"worker_id": "worker-timeout-db-offline-1"},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row.status, "offline")
            self.assertGreaterEqual(int(row.consecutive_timeout_count or 0), 1)

    def test_worker_state_report_updates_scheduler_overview_and_poll_gate(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-state-report-1",
                "hostname": "host-state-report-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        state = self.client.post(
            "/internal/v1/worker/state/report",
            json={
                "worker_id": "worker-state-report-1",
                "status": "offline",
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-State-1",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 9,
                        "temperature_c": 41,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
                "model_cache_items": [],
                "pinned_bytes": 0,
                "pinned_ratio": 0,
                "cache_full": False,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(state.status_code, 200)
        self.assertEqual(state.json()["data"]["status"], "offline")
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-state-report-1"
        )
        self.assertEqual(worker["status"], "offline")
        self.assertEqual(len(worker["gpus"]), 1)
        self.assertEqual(worker["gpus"][0]["gpu_name"], "GPU-State-1")
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-state-report-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "WORKER_OFFLINE")
        self.assertIsNone(poll.json()["data"]["task"])

    def test_scheduler_health_snapshot_detects_available_worker_for_pending_task(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-health-scan-1",
                "hostname": "host-health-scan-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Health-Scan",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 10,
                        "temperature_c": 42,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET is_normal = 1,
                        normal_since = :normal_since
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-health-scan-1",
                    "normal_since": now_utc8() - timedelta(seconds=30),
                },
            )
            db.commit()
        submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-health-scan-1",
                "priority": 9,
                "workflow_json": {"nodes": [{"id": 200}], "required_vram_mb": 4096},
            },
        )
        self.assertEqual(submit.status_code, 200)
        with self.SessionLocal() as db:
            repo = TaskRepository(db)
            snapshot = repo.scheduler_health_snapshot(task_id_limit=5, worker_id_limit=5)
        self.assertEqual(int(snapshot.get("pending_count") or 0), 1)
        self.assertIn("available_worker_count", snapshot)
        self.assertIsInstance(snapshot.get("available_worker_ids") or [], list)
        self.assertIn(int(submit.json()["data"]["task_id"]), snapshot.get("pending_task_ids") or [])
        self.assertGreaterEqual(float(snapshot.get("queue_wait_p99_seconds") or 0.0), 0.0)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-health-scan-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        self.assertEqual(poll.json()["data"]["task"]["task_id"], submit.json()["data"]["task_id"])

    def test_scheduler_stall_alert_log_contains_snapshot(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-stall-alert-1",
                "hostname": "host-stall-alert-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Stall-Alert",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 5,
                        "temperature_c": 40,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={"worker_id": "worker-stall-alert-1", "status": "online"},
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        task_resp = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-stall-alert-1",
                "priority": 8,
                "workflow_json": {"nodes": [{"id": 201}]},
            },
        )
        self.assertEqual(task_resp.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET is_normal = 1,
                        normal_since = :normal_since
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-stall-alert-1",
                    "normal_since": now_utc8() - timedelta(seconds=20),
                },
            )
            db.commit()
            repo = TaskRepository(db)
            snapshot = repo.scheduler_health_snapshot(task_id_limit=5, worker_id_limit=5)
            repo.log_scheduler_stall_alert(snapshot, stall_duration_seconds=61.0)
            db.commit()
            row = db.execute(
                text(
                    """
                    SELECT event, detail
                    FROM scheduling_logs
                    WHERE event = 'scheduler_stall_alert'
                    ORDER BY id DESC
                    LIMIT 1
                    """
                )
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row.event, "scheduler_stall_alert")
            detail = row.detail
            if isinstance(detail, str):
                detail = json.loads(detail)
            self.assertGreaterEqual(float(detail.get("stall_duration_seconds") or 0.0), 60.0)
            self.assertIsInstance(detail.get("available_worker_ids") or [], list)
            self.assertIn(int(task_resp.json()["data"]["task_id"]), detail.get("pending_task_ids") or [])

    def test_dispatch_100_concurrent_tasks_under_10_seconds(self):
        worker_ids = []
        worker_total = 20
        for idx in range(worker_total):
            worker_id = f"worker-100c-{idx}"
            worker_ids.append(worker_id)
            reg = self.client.post(
                "/internal/v1/worker/register",
                json={
                    "worker_id": worker_id,
                    "hostname": f"host-100c-{idx}",
                    "ip": "127.0.0.1",
                "max_concurrency": 10,
                    "gpus": [
                        {
                            "gpu_index": 0,
                            "gpu_name": f"GPU-100c-{idx}",
                            "total_memory_mb": 24576,
                            "used_memory_mb": 1024,
                            "utilization_percent": 8,
                            "temperature_c": 42,
                            "process_count": 0,
                            "processes": [],
                        }
                    ],
                },
                headers=self.worker_headers,
            )
            self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET is_normal = 1,
                        normal_since = :normal_since
                    WHERE worker_id IN (
                        SELECT id FROM workers WHERE worker_id LIKE 'worker-100c-%'
                    )
                    """
                ),
                {"normal_since": now_utc8() - timedelta(seconds=30)},
            )
            db.commit()
        task_total = 100
        for idx in range(task_total):
            submit = self.client.post(
                "/api/v1/task",
                json={
                    "client_request_id": f"req-100c-{idx}",
                    "priority": 10 if idx < 10 else 5,
                    "workflow_json": {"nodes": [{"id": 300 + idx}]},
                },
            )
            self.assertEqual(submit.status_code, 200)
        for worker_id in worker_ids:
            hb = self.client.post(
                "/internal/v1/worker/heartbeat",
                json={"worker_id": worker_id, "status": "online"},
                headers=self.worker_headers,
            )
            self.assertEqual(hb.status_code, 200)
            tasks = hb.json()["data"]["dispatch"].get("tasks") or []
            if not tasks:
                continue
            ack_items = [
                {"task_id": int(task_item["task_id"]), "accepted": True, "eta_sec": 1} for task_item in tasks
            ]
            ack = self.client.post(
                "/internal/v1/worker/task/ack",
                json={"worker_id": worker_id, "items": ack_items},
                headers=self.worker_headers,
            )
            self.assertEqual(ack.status_code, 200)
            for task_item in tasks:
                task_id = int(task_item["task_id"])
                report = self.client.post(
                    f"/internal/v1/worker/task/{task_id}/report",
                    json={"worker_id": worker_id, "status": "succeeded", "outputs": []},
                    headers=self.worker_headers,
                )
                self.assertEqual(report.status_code, 200)
        with self.SessionLocal() as db:
            pending_count = int(
                db.execute(
                    text(
                        "SELECT COUNT(1) AS cnt FROM tasks "
                        "WHERE client_request_id LIKE 'req-100c-%' AND status='pending'"
                    )
                ).scalar_one()
            )
        self.assertEqual(pending_count, 0)
        with self.SessionLocal() as db:
            rows = list(
                db.execute(
                    text(
                        """
                        SELECT id, created_at, assigned_at
                        FROM tasks
                        WHERE client_request_id LIKE 'req-100c-%'
                        """
                    )
                ).fetchall()
            )
        wait_seconds = []
        for row in rows:
            created_at = row.created_at if isinstance(row.created_at, datetime) else now_utc8()
            assigned_at = row.assigned_at if isinstance(row.assigned_at, datetime) else now_utc8()
            wait_seconds.append(max(0.0, (assigned_at - created_at).total_seconds()))
        wait_seconds.sort()
        p99_index = max(0, min(len(wait_seconds) - 1, int(len(wait_seconds) * 0.99) - 1))
        p99_wait = wait_seconds[p99_index] if wait_seconds else 0.0
        self.assertLess(p99_wait, 10.0)

    def test_task_create_persists_required_models_and_signature(self):
        submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-models-signature-1",
                "priority": 8,
                "workflow_json": {
                    "nodes": [{"id": 100}],
                    "required_models": ["models/a.safetensors", "models/b.safetensors"],
                },
            },
        )
        self.assertEqual(submit.status_code, 200)
        task_id = int(submit.json()["data"]["task_id"])
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT required_models, workflow_signature FROM tasks WHERE id = :task_id"),
                {"task_id": task_id},
            ).fetchone()
            self.assertIsNotNone(row)
            required_models = row.required_models
            self.assertIsInstance(required_models, str)
            self.assertIn("models/a.safetensors", required_models)
            self.assertIn("models/b.safetensors", required_models)
            self.assertIsInstance(row.workflow_signature, str)
            self.assertEqual(len(row.workflow_signature), 64)

    def test_cache_affinity_prefers_model_hit_task(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-affinity-1",
                "hostname": "host-affinity-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={
                "worker_id": "worker-affinity-1",
                "model_cache_items": [
                    {
                        "model_key": "checkpoints/hit-model.safetensors",
                        "status": "ready",
                        "ref_count": 0,
                        "pin": False,
                        "size_bytes": 2048,
                        "source": "heartbeat",
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        miss_submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-affinity-miss",
                "priority": 10,
                "workflow_json": {"nodes": [{"id": 201}], "required_models": ["miss-model.safetensors"]},
            },
        )
        hit_submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-affinity-hit",
                "priority": 10,
                "workflow_json": {"nodes": [{"id": 202}], "required_models": ["hit-model.safetensors"]},
            },
        )
        self.assertEqual(miss_submit.status_code, 200)
        self.assertEqual(hit_submit.status_code, 200)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-affinity-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        task = poll.json()["data"]["task"]
        self.assertIsNotNone(task)
        self.assertEqual(task["task_id"], hit_submit.json()["data"]["task_id"])

    def test_heartbeat_dispatch_and_ack_accept(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-dispatch-ack-1",
                "hostname": "host-dispatch-ack-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-dispatch-ack-1", "priority": 10, "workflow_json": {"nodes": [{"id": 301}]}},
        )
        self.assertEqual(submit.status_code, 200)
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={"worker_id": "worker-dispatch-ack-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        dispatch = hb.json()["data"]["dispatch"]
        self.assertEqual(dispatch["code"], "OK")
        task_id = int(dispatch["tasks"][0]["task_id"])
        ack = self.client.post(
            "/internal/v1/worker/task/ack",
            json={
                "worker_id": "worker-dispatch-ack-1",
                "items": [{"task_id": task_id, "accepted": True, "eta_sec": 1}],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json()["data"]["acked"], 1)
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT status, assigned_worker_id FROM tasks WHERE id = :task_id"),
                {"task_id": task_id},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(str(row.status), "assigned")
            self.assertIsNotNone(row.assigned_worker_id)

    def test_heartbeat_dispatch_ack_reject_requeues_task(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-dispatch-ack-2",
                "hostname": "host-dispatch-ack-2",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-dispatch-ack-2", "priority": 10, "workflow_json": {"nodes": [{"id": 302}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = int(submit.json()["data"]["task_id"])
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={"worker_id": "worker-dispatch-ack-2"},
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        dispatch = hb.json()["data"]["dispatch"]
        self.assertEqual(dispatch["code"], "OK")
        ack = self.client.post(
            "/internal/v1/worker/task/ack",
            json={
                "worker_id": "worker-dispatch-ack-2",
                "items": [{"task_id": task_id, "accepted": False, "reason": "busy"}],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json()["data"]["requeued"], 1)
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT status, error_code, assigned_worker_id FROM tasks WHERE id = :task_id"),
                {"task_id": task_id},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(str(row.status), "pending")
            self.assertEqual(str(row.error_code), "DISPATCH_RETRY")
            self.assertIsNone(row.assigned_worker_id)

    def test_dispatch_ack_timeout_rolls_back_and_reschedules(self):
        settings = get_settings()
        original_timeout = int(settings.api.DISPATCH_ACK_TIMEOUT_SEC)
        settings.api.DISPATCH_ACK_TIMEOUT_SEC = 0
        try:
            self.client.post(
                "/internal/v1/worker/register",
                json={
                    "worker_id": "worker-dispatch-timeout-a",
                    "hostname": "host-dispatch-timeout-a",
                    "ip": "127.0.0.1",
                    "max_concurrency": 1,
                    "gpus": [],
                },
                headers=self.worker_headers,
            )
            self.client.post(
                "/internal/v1/worker/register",
                json={
                    "worker_id": "worker-dispatch-timeout-b",
                    "hostname": "host-dispatch-timeout-b",
                    "ip": "127.0.0.1",
                    "max_concurrency": 1,
                    "gpus": [],
                },
                headers=self.worker_headers,
            )
            submit = self.client.post(
                "/api/v1/task",
                json={
                    "client_request_id": "req-dispatch-timeout-1",
                    "priority": 10,
                    "workflow_json": {"nodes": [{"id": 303}]},
                },
            )
            self.assertEqual(submit.status_code, 200)
            task_id = int(submit.json()["data"]["task_id"])
            hb_a = self.client.post(
                "/internal/v1/worker/heartbeat",
                json={"worker_id": "worker-dispatch-timeout-a"},
                headers=self.worker_headers,
            )
            self.assertEqual(hb_a.status_code, 200)
            self.assertEqual(hb_a.json()["data"]["dispatch"]["code"], "OK")
            hb_b = self.client.post(
                "/internal/v1/worker/heartbeat",
                json={"worker_id": "worker-dispatch-timeout-b"},
                headers=self.worker_headers,
            )
            self.assertEqual(hb_b.status_code, 200)
            self.assertEqual(hb_b.json()["data"]["dispatch"]["code"], "OK")
            with self.SessionLocal() as db:
                row = db.execute(
                    text("SELECT status, error_code, assigned_worker_id FROM tasks WHERE id = :task_id"),
                    {"task_id": task_id},
                ).fetchone()
                worker_b_id = db.execute(
                    text("SELECT id FROM workers WHERE worker_id = 'worker-dispatch-timeout-b'"),
                ).scalar_one()
                self.assertIsNotNone(row)
                self.assertEqual(str(row.status), "assigned")
                self.assertEqual(str(row.error_code), "DISPATCH_ACK_TIMEOUT")
                self.assertEqual(int(row.assigned_worker_id), int(worker_b_id))
        finally:
            settings.api.DISPATCH_ACK_TIMEOUT_SEC = original_timeout

    def test_dispatch_ack_duplicate_message_is_ignored(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-dispatch-dup-1",
                "hostname": "host-dispatch-dup-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-dispatch-dup-1", "priority": 10, "workflow_json": {"nodes": [{"id": 304}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = int(submit.json()["data"]["task_id"])
        hb = self.client.post(
            "/internal/v1/worker/heartbeat",
            json={"worker_id": "worker-dispatch-dup-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(hb.status_code, 200)
        self.assertEqual(hb.json()["data"]["dispatch"]["code"], "OK")
        ack_1 = self.client.post(
            "/internal/v1/worker/task/ack",
            json={
                "worker_id": "worker-dispatch-dup-1",
                "items": [{"task_id": task_id, "accepted": True, "eta_sec": 1}],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(ack_1.status_code, 200)
        self.assertEqual(ack_1.json()["data"]["acked"], 1)
        ack_2 = self.client.post(
            "/internal/v1/worker/task/ack",
            json={
                "worker_id": "worker-dispatch-dup-1",
                "items": [{"task_id": task_id, "accepted": True, "eta_sec": 1}],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(ack_2.status_code, 200)
        self.assertEqual(ack_2.json()["data"]["acked"], 0)
        self.assertEqual(ack_2.json()["data"]["ignored"], 1)

    def test_preheat_pull_and_report(self):
        analyzer_module = importlib.import_module("master.app.services.preheat_analyzer")
        original_build_plans = analyzer_module.PreheatAnalyzer.build_plans

        def _fake_build_plans(self, window_min: int, limit: int) -> list[PreheatPlan]:
            _ = self
            _ = window_min
            _ = limit
            return [
                PreheatPlan(
                    plan_id="plan-1",
                    model_key="models/preheat-a.safetensors",
                    priority=5,
                    target_selector={"worker": "worker-preheat-1"},
                    expire_at=now_utc8() + timedelta(minutes=10),
                    reason="hotset",
                )
            ]

        analyzer_module.PreheatAnalyzer.build_plans = _fake_build_plans
        try:
            pull = self.client.post(
                "/internal/v1/preheat/pull",
                json={"worker_id": "worker-preheat-1", "limit": 10},
                headers=self.worker_headers,
            )
            self.assertEqual(pull.status_code, 200)
            rows = pull.json()["data"]
            self.assertIsInstance(rows, list)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["plan_id"], "plan-1")
            self.assertEqual(rows[0]["model_key"], "models/preheat-a.safetensors")

            report = self.client.post(
                "/internal/v1/preheat/report",
                json={"plan_id": "plan-1", "success": True, "detail": "ok"},
                headers=self.worker_headers,
            )
            self.assertEqual(report.status_code, 200)
            self.assertTrue(report.json()["data"]["accepted"])
            with self.SessionLocal() as db:
                row = db.execute(
                    text("SELECT plan_id, success, detail FROM preheat_reports WHERE plan_id = :plan_id"),
                    {"plan_id": "plan-1"},
                ).fetchone()
                self.assertIsNotNone(row)
                self.assertEqual(str(row.plan_id), "plan-1")
                self.assertEqual(int(row.success), 1)
                self.assertEqual(str(row.detail), "ok")
        finally:
            analyzer_module.PreheatAnalyzer.build_plans = original_build_plans

    def test_preheat_reports_query_by_plan_and_window(self):
        r1 = self.client.post(
            "/internal/v1/preheat/report",
            json={"plan_id": "plan-q-1", "success": True, "detail": "done"},
            headers=self.worker_headers,
        )
        r2 = self.client.post(
            "/internal/v1/preheat/report",
            json={"plan_id": "plan-q-2", "success": False, "detail": "failed"},
            headers=self.worker_headers,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)

        by_plan = self.client.get(
            "/internal/v1/preheat/reports",
            params={"plan_id": "plan-q-2", "page": 1, "page_size": 10},
            headers=self.worker_headers,
        )
        self.assertEqual(by_plan.status_code, 200)
        payload = by_plan.json()["data"]
        self.assertEqual(int(payload["total"]), 1)
        self.assertEqual(len(payload["items"]), 1)
        self.assertEqual(str(payload["items"][0]["plan_id"]), "plan-q-2")
        self.assertEqual(bool(payload["items"][0]["success"]), False)

        future = isoformat_utc8(now_utc8() + timedelta(days=1))
        by_window = self.client.get(
            "/internal/v1/preheat/reports",
            params={"start_at": future, "page": 1, "page_size": 10},
            headers=self.worker_headers,
        )
        self.assertEqual(by_window.status_code, 200)
        self.assertEqual(int(by_window.json()["data"]["total"]), 0)

    def test_preheat_reports_summary(self):
        self.client.post(
            "/internal/v1/preheat/report",
            json={"plan_id": "plan-s-1", "success": True, "detail": "ok-1"},
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/preheat/report",
            json={"plan_id": "plan-s-1", "success": False, "detail": "err-1"},
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/preheat/report",
            json={"plan_id": "plan-s-2", "success": False, "detail": "err-2"},
            headers=self.worker_headers,
        )

        summary = self.client.get(
            "/internal/v1/preheat/reports/summary",
            params={"plan_id": "plan-s-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(summary.status_code, 200)
        data = summary.json()["data"]
        self.assertEqual(int(data["failed_count"]), 1)
        self.assertEqual(float(data["success_rate"]), 0.5)
        self.assertIsNotNone(data["latest_failed"])
        self.assertEqual(str(data["latest_failed"]["plan_id"]), "plan-s-1")
        self.assertEqual(str(data["latest_failed"]["detail"]), "err-1")

        future = isoformat_utc8(now_utc8() + timedelta(days=1))
        empty_summary = self.client.get(
            "/internal/v1/preheat/reports/summary",
            params={"start_at": future},
            headers=self.worker_headers,
        )
        self.assertEqual(empty_summary.status_code, 200)
        empty_data = empty_summary.json()["data"]
        self.assertEqual(int(empty_data["failed_count"]), 0)
        self.assertEqual(float(empty_data["success_rate"]), 0.0)
        self.assertIsNone(empty_data["latest_failed"])

    def test_stage_c_count_and_progress_monotonic(self):
        """验证 Stage C 计数与进度规则：任务计数增减正确，进度单调且完成时归 100。"""
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-c1",
                "hostname": "host-c1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-c1", "priority": 10, "workflow_json": {"nodes": [{"id": 10}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-c1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        second_poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-c1"},
            headers=self.worker_headers,
        )
        self.assertEqual(second_poll.status_code, 200)
        self.assertEqual(second_poll.json()["data"]["code"], "MAX_CONCURRENCY_REACHED")
        with self.SessionLocal() as db:
            worker_count = db.execute(
                text("SELECT current_task_count FROM workers WHERE worker_id = :wid"),
                {"wid": "worker-c1"},
            ).scalar_one()
            self.assertEqual(worker_count, 1)
        running_20 = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={"worker_id": "worker-c1", "status": "running", "progress": 20},
            headers=self.worker_headers,
        )
        self.assertEqual(running_20.status_code, 200)
        running_10 = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={"worker_id": "worker-c1", "status": "running", "progress": 10},
            headers=self.worker_headers,
        )
        self.assertEqual(running_10.status_code, 200)
        done = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={"worker_id": "worker-c1", "status": "completed", "outputs": []},
            headers=self.worker_headers,
        )
        self.assertEqual(done.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT t.status, t.progress, t.schedule_attempt, w.current_task_count
                    FROM tasks t
                    JOIN workers w ON w.id = t.assigned_worker_id
                    WHERE t.id = :task_id
                    """
                ),
                {"task_id": int(task_id)},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row.status, "completed")
            self.assertEqual(row.progress, 100)
            self.assertEqual(row.schedule_attempt, 1)
            self.assertEqual(row.current_task_count, 0)

    def test_stage_c_assigned_timeout_requeue(self):
        """验证 assigned 超时回收：任务应重派给其他可用 Worker，并增加重试计数。"""
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-c2a",
                "hostname": "host-c2a",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-c2b",
                "hostname": "host-c2b",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-c2", "priority": 8, "workflow_json": {"nodes": [{"id": 20}]}},
        )
        task_id = submit.json()["data"]["task_id"]
        self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-c2a"},
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            db.execute(
                text("UPDATE tasks SET assigned_at = :t WHERE id = :task_id"),
                {"t": now_utc8() - timedelta(seconds=120), "task_id": int(task_id)},
            )
            db.commit()
        poll_b = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-c2b"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll_b.status_code, 200)
        with self.SessionLocal() as db:
            task_row = db.execute(
                text("SELECT status, retry_count, error_code, assigned_worker_id FROM tasks WHERE id = :task_id"),
                {"task_id": int(task_id)},
            ).fetchone()
            worker_b_id = db.execute(
                text("SELECT id FROM workers WHERE worker_id = 'worker-c2b'"),
            ).scalar_one()
            self.assertIsNotNone(task_row)
            self.assertEqual(task_row.status, "assigned")
            self.assertEqual(task_row.retry_count, 1)
            self.assertEqual(task_row.error_code, "ASSIGNED_EXPIRED_REQUEUE")
            self.assertEqual(task_row.assigned_worker_id, worker_b_id)

    def test_stage_c_offline_recovery_fail_when_retry_exhausted(self):
        """验证离线恢复失败路径：重试耗尽后任务应失败并释放原 Worker 负载计数。"""
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-c3a",
                "hostname": "host-c3a",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-c3b",
                "hostname": "host-c3b",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-c3", "priority": 6, "workflow_json": {"nodes": [{"id": 30}]}},
        )
        task_id = submit.json()["data"]["task_id"]
        self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-c3a"},
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            db.execute(text("UPDATE tasks SET max_retries = 0 WHERE id = :task_id"), {"task_id": int(task_id)})
            db.execute(
                text(
                    """
                    UPDATE workers
                    SET last_heartbeat = :hb, status = 'online', consecutive_timeout_count = 1
                    WHERE worker_id = 'worker-c3a'
                    """
                ),
                {"hb": now_utc8() - timedelta(seconds=300)},
            )
            db.commit()
        self.client.post("/internal/v1/worker/poll", json={"worker_id": "worker-c3b"}, headers=self.worker_headers)
        with self.SessionLocal() as db:
            task_row = db.execute(
                text("SELECT status, error_code FROM tasks WHERE id = :task_id"),
                {"task_id": int(task_id)},
            ).fetchone()
            worker_a_count = db.execute(
                text("SELECT current_task_count FROM workers WHERE worker_id = 'worker-c3a'"),
            ).scalar_one()
            self.assertEqual(task_row.status, "failed")
            self.assertEqual(task_row.error_code, "WORKER_OFFLINE_MAX_RETRIES")
            self.assertEqual(worker_a_count, 0)

    def test_stage_d_webapp_heat_and_recent_affinity_dispatch(self):
        """验证 Stage D 热度调度：最近运行过相同 WebApp 的空闲节点优先接单。"""
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-d1",
                "hostname": "host-d1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-D1",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 2048,
                        "utilization_percent": 0,
                        "temperature_c": 40,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-d2",
                "hostname": "host-d2",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-D2",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 2048,
                        "utilization_percent": 0,
                        "temperature_c": 40,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        submit1 = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-d1",
                "priority": 10,
                "webapp_id": "wa-1",
                "workflow_json": {"nodes": [{"id": 40}]},
            },
        )
        task1 = submit1.json()["data"]["task_id"]
        poll1 = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-d1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll1.status_code, 200)
        self.assertEqual(poll1.json()["data"]["task"]["task_id"], task1)
        self.client.post(
            f"/internal/v1/worker/task/{task1}/report",
            json={"worker_id": "worker-d1", "status": "completed", "outputs": []},
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            heat_row = db.execute(
                text(
                    """
                    SELECT h.heat_score, h.consecutive_count
                    FROM worker_webapp_heat h
                    JOIN workers w ON w.id = h.worker_id
                    WHERE w.worker_id = 'worker-d1' AND h.webapp_id = 'wa-1'
                    """
                )
            ).fetchone()
            self.assertIsNotNone(heat_row)
            self.assertGreater(float(heat_row.heat_score), 0.0)
            self.assertEqual(int(heat_row.consecutive_count), 1)
        with self.SessionLocal() as db:
            worker_d2_id = db.execute(text("SELECT id FROM workers WHERE worker_id = 'worker-d2'")).scalar_one()
            db.execute(
                text(
                    """
                    INSERT INTO worker_webapp_heat(worker_id, webapp_id, heat_score, consecutive_count)
                    VALUES (:wid, 'wa-1', 0.0, 0)
                    """
                ),
                {"wid": worker_d2_id},
            )
            db.commit()
        submit2 = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-d2",
                "priority": 10,
                "webapp_id": "wa-1",
                "workflow_json": {"nodes": [{"id": 41}]},
            },
        )
        task2 = submit2.json()["data"]["task_id"]
        poll_high = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-d1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll_high.status_code, 200)
        self.assertEqual(poll_high.json()["data"]["code"], "OK")
        self.assertEqual(poll_high.json()["data"]["task"]["task_id"], task2)
        poll_low = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-d2"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll_low.status_code, 200)
        self.assertEqual(poll_low.json()["data"]["code"], "NO_TASK")

    def test_stage_d_webapp_heat_decay_batch_sql(self):
        """验证热度批量衰减 SQL：高热度按比例衰减，低热度按阈值归零。"""
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-d3",
                "hostname": "host-d3",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        with self.SessionLocal() as db:
            worker_id = db.execute(text("SELECT id FROM workers WHERE worker_id = 'worker-d3'")).scalar_one()
            db.execute(
                text(
                    """
                    INSERT INTO worker_webapp_heat(worker_id, webapp_id, heat_score, consecutive_count)
                    VALUES (:wid, 'wa-decay-a', 10.0, 3),
                           (:wid, 'wa-decay-b', 0.005, 1)
                    """
                ),
                {"wid": worker_id},
            )
            db.commit()
        with self.SessionLocal() as db:
            repo = TaskRepository(db)
            changed = repo.decay_webapp_heat(decay_factor=0.5, min_score=0.01)
            self.assertGreaterEqual(changed, 2)
        with self.SessionLocal() as db:
            rows = db.execute(
                text(
                    """
                    SELECT webapp_id, heat_score
                    FROM worker_webapp_heat
                    WHERE webapp_id IN ('wa-decay-a', 'wa-decay-b')
                    ORDER BY webapp_id ASC
                    """
                )
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0].webapp_id, "wa-decay-a")
            self.assertAlmostEqual(float(rows[0].heat_score), 5.0, places=6)
            self.assertEqual(rows[1].webapp_id, "wa-decay-b")
            self.assertAlmostEqual(float(rows[1].heat_score), 0.0, places=6)

    def test_stage_d_cancel_grace_converges_cancelling(self):
        """验证取消请求进入 cancelling 后会写入宽限期，并在超时后收敛为 cancelled。"""
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-cancel-1",
                "hostname": "host-cancel-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-cancel-1", "priority": 10, "workflow_json": {"nodes": [{"id": 51}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-cancel-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        running = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={"worker_id": "worker-cancel-1", "status": "running", "progress": 5},
            headers=self.worker_headers,
        )
        self.assertEqual(running.status_code, 200)
        cancel = self.client.post(f"/api/v1/task/{task_id}/cancel", json={})
        self.assertEqual(cancel.status_code, 200)
        self.assertEqual(cancel.json()["data"]["status"], "cancelling")
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT status, timeout_at
                    FROM tasks
                    WHERE id = :task_id
                    """
                ),
                {"task_id": int(task_id)},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row.status, "cancelling")
            self.assertIsNotNone(row.timeout_at)
            db.execute(
                text(
                    """
                    UPDATE tasks
                    SET timeout_at = :past
                    WHERE id = :task_id
                    """
                ),
                {"past": now_utc8() - timedelta(seconds=1), "task_id": int(task_id)},
            )
            db.commit()
        with self.SessionLocal() as db:
            repo = TaskRepository(db)
            moved = repo.recover_stuck_cancelling_tasks(batch_size=10)
            self.assertEqual(moved, 1)
        with self.SessionLocal() as db:
            row = db.execute(
                text(
                    """
                    SELECT t.status, t.error_code, w.current_task_count
                    FROM tasks t
                    JOIN workers w ON w.id = t.assigned_worker_id
                    WHERE t.id = :task_id
                    """
                ),
                {"task_id": int(task_id)},
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row.status, "cancelled")
            self.assertEqual(row.error_code, "CANCEL_GRACE_EXCEEDED")
            self.assertEqual(int(row.current_task_count), 0)

    def test_scheduler_ui_page_available(self):
        resp = self.client.get("/api/v1/scheduler-ui")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("调度测试台", resp.text)

    def test_webapp_tasks_page_redirects_to_manage_panel(self):
        self._login_webapp_user(
            "admin-page-1",
            "Admin Page",
            user_role="admin",
            permissions=["comfy_master:create"],
        )
        redirect_resp = self.client.get("/api/v1/webapp/tasks-page", follow_redirects=False)
        self.assertEqual(redirect_resp.status_code, 302)
        self.assertEqual(redirect_resp.headers["location"], "/api/v1/webapp/manage-page?panel=tasks")

        resp = self.client.get("/api/v1/webapp/manage-page?panel=tasks")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("id=\"task-management-toggle\"", resp.text)
        self.assertIn("switchManagementPanel('tasks')", resp.text)
        self.assertIn("id=\"task-management-panel\"", resp.text)
        self.assertIn("id=\"task-filter-status\"", resp.text)
        self.assertIn("id=\"task-filter-search\"", resp.text)
        self.assertIn("applyTaskSearch()", resp.text)
        self.assertIn("refreshTasks()", resp.text)
        self.assertIn("deleteTask", resp.text)
        self.assertIn("downloadTaskOutputs", resp.text)
        self.assertIn("/api/v1/task/${encodeURIComponent(taskId)}/outputs", resp.text)
        self.assertIn("viewTaskError", resp.text)
        self.assertIn("id=\"worker-search-input\"", resp.text)
        self.assertIn("refreshWorkerMonitor()", resp.text)
        self.assertIn("['pending', 'running', 'assigned'].includes(normalizeTaskStatus(task.status))", resp.text)
        self.assertIn("['failed', 'cancelled'].includes(normalizeTaskStatus(task.status))", resp.text)
        self.assertIn("document.addEventListener('visibilitychange'", resp.text)
        self.assertIn("since_days=15", resp.text)
        self.assertIn("task-error-modal", resp.text)
        self.assertIn("formatDateTimeUtc8", resp.text)
        self.assertIn("canViewPublishedWebapps", resp.text)
        self.assertIn("scheduler-log-list", resp.text)

    def test_delete_failed_or_cancelled_task(self):
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-delete-task-1", "priority": 10, "workflow_json": {"nodes": [{"id": 71}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE tasks
                    SET status = 'failed',
                        error_code = 'TEST_FAILED',
                        error_message = 'failed for delete test'
                    WHERE id = :task_id
                    """
                ),
                {"task_id": int(task_id)},
            )
            db.commit()

        delete_resp = self.client.request("DELETE", f"/api/v1/task/{task_id}")
        self.assertEqual(delete_resp.status_code, 200)
        self.assertTrue(delete_resp.json()["data"]["deleted"])

        with self.SessionLocal() as db:
            row = db.execute(text("SELECT id FROM tasks WHERE id = :task_id"), {"task_id": int(task_id)}).fetchone()
            self.assertIsNone(row)

    def test_get_task_outputs_returns_download_urls(self):
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-task-outputs-1", "priority": 2, "workflow_json": {"nodes": [{"id": 81}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        with self.SessionLocal() as db:
            db.execute(
                text("UPDATE tasks SET status = 'completed', outputs = :outputs WHERE id = :task_id"),
                {
                    "task_id": int(task_id),
                    "outputs": json.dumps(
                        [
                            {"filename": "result-a.png"},
                            {"filename": "result-b.json"},
                        ]
                    ),
                },
            )
            db.commit()

        resp = self.client.get(f"/api/v1/task/{task_id}/outputs")
        self.assertEqual(resp.status_code, 200)
        items = resp.json()["data"]["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["url"], f"/api/v1/task/{task_id}/output/result-a.png")
        self.assertEqual(items[1]["url"], f"/api/v1/task/{task_id}/output/result-b.json")

    def test_webapp_manage_page_uses_admin_scope_for_listing(self):
        self._login_webapp_user(
            "admin-manage-1",
            "Admin Manage",
            user_role="admin",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        resp = self.client.get("/api/v1/webapp/manage-page")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("WebApp 管理", resp.text)
        self.assertIn("getManageScope", resp.text)
        self.assertIn("/api/v1/webapps?page=1&page_size=100&scope=${encodeURIComponent(scope)}", resp.text)
        self.assertIn("/api/v1/webapp/${encodeURIComponent(webappId)}?scope=${encodeURIComponent(scope)}", resp.text)
        self.assertIn("id=\"auth-action-button\"", resp.text)
        self.assertIn(">登录<", resp.text)
        self.assertIn("document.addEventListener('click'", resp.text)
        self.assertLess(resp.text.index(">ComfyUI<"), resp.text.index(">发布管理<"))
        self.assertIn(">发布管理<", resp.text)
        self.assertIn(">任务管理<", resp.text)
        self.assertIn(">节点管理<", resp.text)
        self.assertIn("节点管理", resp.text)
        self.assertIn("switchManagementPanel('publish')", resp.text)
        self.assertIn("switchManagementPanel('workers')", resp.text)
        self.assertIn("id=\"worker-monitor-toggle\"", resp.text)
        self.assertIn("id=\"publish-management-toggle\"", resp.text)
        self.assertIn("id=\"create-webapp-button\"", resp.text)
        self.assertLess(resp.text.index(">已发布<"), resp.text.index("id=\"create-webapp-button\""))
        self.assertIn("id=\"publish-search-input\"", resp.text)
        self.assertIn("applyPublishSearch()", resp.text)
        self.assertIn("id=\"worker-search-input\"", resp.text)
        self.assertIn("applyWorkerSearch()", resp.text)
        self.assertIn("hidden", resp.text)
        self.assertIn("id=\"worker-monitor-panel\"", resp.text)
        self.assertIn("loadWorkerMonitor", resp.text)
        self.assertIn("最后运行 Webapp", resp.text)
        self.assertIn("/api/v1/scheduler/overview?limit=20", resp.text)

    def test_webapp_manage_page_redirects_to_login_when_unauthenticated(self):
        settings = get_settings()
        settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        self.client.cookies.clear()
        resp = self.client.get("/api/v1/webapp/manage-page", follow_redirects=False)
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["location"], "/api/v1/webapp/login-page")

    def test_task_list_supports_worker_id_and_since_days(self):
        runner_headers = self._user_headers(
            "runner-task-list-1",
            "Runner Task List",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-task-list-1",
                "hostname": "host-task-list-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        recent_submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-list-recent",
                "priority": 1,
                "workflow_json": {"nodes": [{"id": 610}]},
            },
            headers=runner_headers,
        )
        self.assertEqual(recent_submit.status_code, 200)
        old_submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-list-old",
                "priority": 1,
                "workflow_json": {"nodes": [{"id": 611}]},
            },
            headers=runner_headers,
        )
        self.assertEqual(old_submit.status_code, 200)
        recent_task_id = int(recent_submit.json()["data"]["task_id"])
        old_task_id = int(old_submit.json()["data"]["task_id"])
        with self.SessionLocal() as db:
            worker_row_id = db.execute(
                text("SELECT id FROM workers WHERE worker_id = :worker_id"),
                {"worker_id": "worker-task-list-1"},
            ).scalar_one()
            db.execute(
                text("UPDATE tasks SET assigned_worker_id = :worker_row_id WHERE id = :task_id"),
                {"worker_row_id": worker_row_id, "task_id": recent_task_id},
            )
            db.execute(
                text("UPDATE tasks SET submitted_by_user_id = :user_id WHERE id IN (:recent_task_id, :old_task_id)"),
                {
                    "user_id": "runner-task-list-1",
                    "recent_task_id": recent_task_id,
                    "old_task_id": old_task_id,
                },
            )
            db.execute(
                text("UPDATE tasks SET created_at = :created_at WHERE id = :task_id"),
                {"created_at": now_utc8() - timedelta(days=20), "task_id": old_task_id},
            )
            db.commit()
        resp = self.client.get(
            "/api/v1/tasks",
            params={"page": 1, "page_size": 200, "since_days": 15},
            headers=runner_headers,
        )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()["data"]
        items = payload["items"]
        self.assertEqual(payload["retention_days"], 15)
        self.assertTrue(
            any(
                item["task_id"] == str(recent_task_id) and item["worker_id"] == "worker-task-list-1"
                for item in items
            )
        )
        self.assertFalse(any(item["task_id"] == str(old_task_id) for item in items))

    def test_task_list_includes_worker_failure_reason(self):
        runner_headers = self._user_headers(
            "runner-task-fail-reason-1",
            "Runner Task Fail Reason",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-task-fail-reason-1",
                "hostname": "host-task-fail-reason-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-fail-reason-1",
                "priority": 2,
                "workflow_json": {"nodes": [{"id": 6121}]},
            },
            headers=runner_headers,
        )
        self.assertEqual(submit.status_code, 200)
        task_id = str(submit.json()["data"]["task_id"])
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-task-fail-reason-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        failed_message = "worker runtime failed: model file missing at /models/flux1.safetensors"
        report = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={
                "worker_id": "worker-task-fail-reason-1",
                "status": "failed",
                "error_code": "WORKER_RUNTIME_FAILED",
                "error_message": failed_message,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(report.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text("UPDATE tasks SET submitted_by_user_id = :user_id WHERE id = :task_id"),
                {"user_id": "runner-task-fail-reason-1", "task_id": int(task_id)},
            )
            db.commit()
        tasks_resp = self.client.get(
            "/api/v1/tasks",
            params={"page": 1, "page_size": 50, "since_days": 15},
            headers=runner_headers,
        )
        self.assertEqual(tasks_resp.status_code, 200)
        item = next(row for row in tasks_resp.json()["data"]["items"] if row["task_id"] == task_id)
        self.assertEqual(item["error_code"], "WORKER_RUNTIME_FAILED")
        self.assertEqual(item["error_message"], failed_message)
        self.assertEqual(item["failedReason"], failed_message)
        self.assertEqual(item["assigned_worker_id"], "worker-task-fail-reason-1")

    def test_task_list_isolated_by_current_user(self):
        runner_a_headers = self._user_headers(
            "runner-task-list-a",
            "Runner Task List A",
            permissions=["comfy_master:execute"],
        )
        runner_b_headers = self._user_headers(
            "runner-task-list-b",
            "Runner Task List B",
            permissions=["comfy_master:execute"],
        )
        submit_a = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-isolation-a",
                "priority": 5,
                "workflow_json": {"nodes": [{"id": 701}]},
            },
        )
        submit_b = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-isolation-b",
                "priority": 5,
                "workflow_json": {"nodes": [{"id": 702}]},
            },
        )
        self.assertEqual(submit_a.status_code, 200)
        self.assertEqual(submit_b.status_code, 200)
        task_a_id = submit_a.json()["data"]["task_id"]
        task_b_id = submit_b.json()["data"]["task_id"]
        with self.SessionLocal() as db:
            db.execute(
                text("UPDATE tasks SET submitted_by_user_id = :user_id WHERE id = :task_id"),
                {"user_id": "runner-task-list-a", "task_id": int(task_a_id)},
            )
            db.execute(
                text("UPDATE tasks SET submitted_by_user_id = :user_id WHERE id = :task_id"),
                {"user_id": "runner-task-list-b", "task_id": int(task_b_id)},
            )
            db.commit()
        list_a = self.client.get("/api/v1/tasks", params={"page": 1, "page_size": 50}, headers=runner_a_headers)
        list_b = self.client.get("/api/v1/tasks", params={"page": 1, "page_size": 50}, headers=runner_b_headers)
        self.assertEqual(list_a.status_code, 200)
        self.assertEqual(list_b.status_code, 200)
        task_ids_a = {item["task_id"] for item in list_a.json()["data"]["items"]}
        task_ids_b = {item["task_id"] for item in list_b.json()["data"]["items"]}
        self.assertIn(task_a_id, task_ids_a)
        self.assertNotIn(task_b_id, task_ids_a)
        self.assertIn(task_b_id, task_ids_b)
        self.assertNotIn(task_a_id, task_ids_b)

    def test_new_task_created_at_uses_utc8(self):
        submit = self.client.post(
            "/api/v1/task",
            json={
                "client_request_id": "req-task-created-at-utc8",
                "priority": 3,
                "workflow_json": {"nodes": [{"id": 612}]},
            },
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        resp = self.client.get("/api/v1/tasks", params={"page": 1, "page_size": 20})
        self.assertEqual(resp.status_code, 200)
        item = next(entry for entry in resp.json()["data"]["items"] if entry["task_id"] == task_id)
        created_at = datetime.fromisoformat(item["created_at"])
        self.assertEqual(created_at.utcoffset(), timedelta(hours=8))
        self.assertLess(abs((created_at - now_utc8()).total_seconds()), 10)

    def test_scheduler_overview_has_workers_and_tasks(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-overview-1",
                "hostname": "host-ui-overview-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-ui-overview-1", "priority": 7, "workflow_json": {"nodes": [{"id": 520}]}},
        )
        self.assertEqual(submit.status_code, 200)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-ui-overview-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 30})
        self.assertEqual(overview.status_code, 200)
        payload = overview.json()["data"]
        self.assertIn("summary", payload)
        self.assertIn("workers", payload)
        self.assertIn("recent_tasks", payload)
        self.assertIn("recent_scheduling_logs", payload)
        self.assertGreaterEqual(int(payload["summary"]["total_tasks"]), 1)
        self.assertEqual(int(payload["summary"]["busy_workers"]), 1)
        worker = next(item for item in payload["workers"] if item.get("worker_id") == "worker-ui-overview-1")
        self.assertEqual(int(worker["active_task_count"]), 1)
        self.assertEqual(int(worker["current_task_count"]), 1)
        self.assertEqual(int(worker["active_task_status_counts"]["assigned"]), 1)
        task_id = submit.json()["data"]["task_id"]
        self.assertTrue(any(item.get("task_id") == task_id for item in payload["recent_tasks"]))
        self.assertTrue(any(item.get("task_id") == task_id for item in payload["recent_scheduling_logs"]))

    def test_scheduler_overview_includes_last_completed_webapp(self):
        owner_headers = self._user_headers(
            "owner-last-webapp-1",
            "Owner Last Webapp",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-last-webapp-1",
            "Runner Last Webapp",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-last-webapp-1",
                "hostname": "host-last-webapp-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Last-Webapp",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 0,
                        "temperature_c": 41,
                        "process_count": 0,
                        "processes": [],
                        "normal_since": isoformat_utc8(now_utc8() - timedelta(seconds=11)),
                        "is_normal": True,
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Last Webapp Name",
                "webapp_id": "wa-last-webapp-1",
                "workflow_json": {"nodes": [{"id": 521, "inputs": {"prompt": "last-webapp"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-last-webapp-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        submit = self.client.post(
            "/api/v1/webapp/wa-last-webapp-1/task",
            json={"client_request_id": "req-last-webapp-1", "priority": 9, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-last-webapp-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        report = self.client.post(
            f"/internal/v1/worker/task/{task_id}/report",
            json={
                "worker_id": "worker-last-webapp-1",
                "status": "completed",
                "progress": 100,
                "outputs": [],
                "error_code": None,
                "error_message": None,
                "node_errors": None,
            },
            headers=self.worker_headers,
        )
        self.assertEqual(report.status_code, 200)
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item for item in overview.json()["data"]["workers"] if item.get("worker_id") == "worker-last-webapp-1"
        )
        self.assertEqual(worker["last_webapp_id"], "wa-last-webapp-1")
        self.assertEqual(worker["last_webapp_name"], "Last Webapp Name")

    def test_task_list_and_scheduler_logs_include_webapp_name(self):
        owner_headers = self._user_headers(
            "owner-log-webapp-1",
            "Owner Log Webapp",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-log-webapp-1",
            "Runner Log Webapp",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-log-webapp-1",
                "hostname": "host-log-webapp-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Log-Webapp",
                        "total_memory_mb": 16384,
                        "used_memory_mb": 1024,
                        "utilization_percent": 0,
                        "temperature_c": 42,
                        "process_count": 0,
                        "processes": [],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-log-webapp-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Scheduler Log Webapp",
                "webapp_id": "wa-log-webapp-1",
                "workflow_json": {"nodes": [{"id": 523, "inputs": {"prompt": "scheduler-log"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-log-webapp-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        submit = self.client.post(
            "/api/v1/webapp/wa-log-webapp-1/task",
            json={"client_request_id": "req-log-webapp-1", "priority": 6, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-log-webapp-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        tasks_resp = self.client.get("/api/v1/tasks", params={"page": 1, "page_size": 20})
        self.assertEqual(tasks_resp.status_code, 200)
        task_item = next(item for item in tasks_resp.json()["data"]["items"] if item["task_id"] == task_id)
        self.assertEqual(task_item["webapp_id"], "wa-log-webapp-1")
        self.assertEqual(task_item["webapp_name"], "Scheduler Log Webapp")
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        log_item = next(
            item
            for item in overview.json()["data"]["recent_scheduling_logs"]
            if item["task_id"] == task_id
        )
        self.assertEqual(log_item["webapp_id"], "wa-log-webapp-1")
        self.assertEqual(log_item["webapp_name"], "Scheduler Log Webapp")
        self.assertTrue(log_item["decision_reason"])

    def test_webapp_submit_queues_when_no_idle_worker_matches_gpu_requirements(self):
        owner_headers = self._user_headers(
            "owner-no-eligible-1",
            "Owner No Eligible",
            permissions=["comfy_master:create", "comfy_master:modify", "comfy_master:publish"],
        )
        runner_headers = self._user_headers(
            "runner-no-eligible-1",
            "Runner No Eligible",
            permissions=["comfy_master:execute"],
        )
        self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-no-eligible-1",
                "hostname": "host-no-eligible-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-No-Eligible",
                        "total_memory_mb": 12288,
                        "used_memory_mb": 2048,
                        "utilization_percent": 32,
                        "temperature_c": 50,
                        "process_count": 1,
                        "processes": [
                            {"pid": 8888, "process_name": "python.exe", "used_memory_mb": 1024, "type": "compute"}
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "No Eligible Worker App",
                "webapp_id": "wa-no-eligible-1",
                "workflow_json": {"nodes": [{"id": 522, "inputs": {"prompt": "busy-gpu"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-no-eligible-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-no-eligible-1/task",
            json={"client_request_id": "req-no-eligible-1", "priority": 1, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        with self.SessionLocal() as db:
            row = db.execute(
                text("SELECT status FROM tasks WHERE id = :task_id"),
                {"task_id": int(run_resp.json()["data"]["task_id"])},
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(str(row.status), "pending")

    def test_webapp_submit_and_dispatch_ignore_free_memory_gate(self):
        owner_headers = self._user_headers(
            "owner-free-vram-1",
            "Owner FreeVRAM 1",
            permissions=["comfy_master:create", "comfy_master:modify"],
        )
        runner_headers = self._user_headers(
            "runner-free-vram-1",
            "Runner FreeVRAM 1",
            permissions=["comfy_master:execute"],
        )
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-free-vram-1",
                "hostname": "host-free-vram-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-FreeVRAM",
                        "total_memory_mb": 24576,
                        "used_memory_mb": 22000,
                        "utilization_percent": 10,
                        "temperature_c": 52,
                        "process_count": 1,
                        "processes": [
                            {"pid": 9876, "process_name": "python.exe", "used_memory_mb": 22000, "type": "compute"}
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        updated_at = :updated_at,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-free-vram-1",
                    "normal_since": now_utc8() - timedelta(seconds=120),
                    "updated_at": now_utc8(),
                    "is_normal": True,
                },
            )
            db.commit()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={
                "name": "Free VRAM Gate App",
                "webapp_id": "wa-free-vram-1",
                "workflow_json": {"nodes": [{"id": 523, "inputs": {"prompt": "free-vram-check"}}]},
                "run_mode": "8g",
            },
            headers=owner_headers,
        )
        self.assertEqual(create_resp.status_code, 200)
        publish_resp = self.client.post("/api/v1/webapp/wa-free-vram-1/publish", headers=owner_headers)
        self.assertEqual(publish_resp.status_code, 200)
        run_resp = self.client.post(
            "/api/v1/webapp/wa-free-vram-1/task",
            json={"client_request_id": "req-free-vram-1", "priority": 1, "nodeInfoList": []},
            headers=runner_headers,
        )
        self.assertEqual(run_resp.status_code, 200)
        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-free-vram-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "OK")
        self.assertEqual(poll.json()["data"]["task"]["task_id"], run_resp.json()["data"]["task_id"])

    def test_scheduler_overview_includes_gpu_runtime_details(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-gpu-details-1",
                "hostname": "host-ui-gpu-details-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Details",
                        "gpu_core_count": 96,
                        "total_memory_mb": 24576,
                        "used_memory_mb": 6144,
                        "utilization_percent": 82,
                        "temperature_c": 67,
                        "process_count": 2,
                        "processes": [
                            {"pid": 4321, "process_name": "python.exe", "used_memory_mb": 1024, "type": "compute"},
                            {"pid": 4322, "process_name": "chrome.exe", "used_memory_mb": 128, "type": "graphics"},
                        ],
                        "comfyui_running": True,
                        "comfy_queue_task_count": 3,
                        "overload_since": isoformat_utc8(now_utc8()),
                        "is_overloaded": False,
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        payload = overview.json()["data"]
        self.assertIn("gpu_memory_insufficient_threshold_gb", payload["summary"])
        self.assertIn("gpu_normal_utilization_percent", payload["summary"])
        self.assertIn("gpu_normal_sustained_sec", payload["summary"])
        self.assertIn("gpu_overload_memory_usage_percent", payload["summary"])
        self.assertIn("gpu_overload_utilization_percent", payload["summary"])
        self.assertIn("gpu_overload_sustained_sec", payload["summary"])
        worker = next(item for item in payload["workers"] if item.get("worker_id") == "worker-ui-gpu-details-1")
        self.assertEqual(len(worker["gpus"]), 1)
        gpu = worker["gpus"][0]
        self.assertEqual(gpu["gpu_core_count"], 96)
        self.assertEqual(gpu["process_count"], 2)
        self.assertEqual(len(gpu["processes"]), 2)
        self.assertEqual(gpu["processes"][0]["pid"], 4321)
        self.assertTrue(gpu["comfyui_running"])
        self.assertEqual(gpu["comfy_queue_task_count"], 3)
        self.assertTrue(gpu["has_queued_tasks"])
        self.assertIsNone(gpu["normal_since"])
        self.assertFalse(gpu["is_normal"])
        self.assertIsNotNone(gpu["overload_since"])
        self.assertFalse(gpu["is_overloaded"])

    def test_scheduler_overview_log_time_is_rendered_in_utc8(self):
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    INSERT INTO scheduling_logs
                    (task_id, worker_id, webapp_id, level, event, decision_reason, detail, created_at)
                    VALUES
                    (NULL, NULL, 'wa-log-tz-manual-1', 'info', 'manual_tz_test', 'manual_tz_test', '{}', :created_at)
                    """
                ),
                {"created_at": datetime(2026, 4, 8, 1, 4, 0)},
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        logs = overview.json()["data"]["recent_scheduling_logs"]
        target = next(item for item in logs if item.get("event") == "manual_tz_test")
        self.assertEqual(target["created_at"], "2026-04-08T09:04:00+08:00")

    def test_gpu_overload_requires_strict_threshold_and_sustained_duration(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-gpu-overload-1",
                "hostname": "host-ui-gpu-overload-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Overload",
                        "total_memory_mb": 1000,
                        "used_memory_mb": 100,
                        "utilization_percent": 30,
                        "temperature_c": 66,
                        "process_count": 1,
                        "processes": [
                            {
                                "pid": 9001,
                                "process_name": "python.exe",
                                "used_memory_mb": 100,
                                "type": "compute",
                            }
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-overload-1"
        )
        gpu = worker["gpus"][0]
        self.assertIsNone(gpu["overload_since"])
        self.assertFalse(gpu["is_overloaded"])

    def test_scheduler_overview_ignores_stale_overload_since_when_gpu_metrics_normal(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-gpu-normal-1",
                "hostname": "host-ui-gpu-normal-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Normal",
                        "total_memory_mb": 1000,
                        "used_memory_mb": 41,
                        "utilization_percent": 0,
                        "temperature_c": 52,
                        "process_count": 1,
                        "processes": [
                            {
                                "pid": 9002,
                                "process_name": "helper.exe",
                                "used_memory_mb": 41,
                                "type": "compute",
                            }
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-gpu-overload-1",
                "hostname": "host-ui-gpu-overload-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [
                    {
                        "gpu_index": 0,
                        "gpu_name": "GPU-Overload",
                        "total_memory_mb": 1000,
                        "used_memory_mb": 100,
                        "utilization_percent": 30,
                        "temperature_c": 66,
                        "process_count": 1,
                        "processes": [
                            {
                                "pid": 9001,
                                "process_name": "python.exe",
                                "used_memory_mb": 100,
                                "type": "compute",
                            }
                        ],
                    }
                ],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal,
                        overload_since = :overload_since,
                        is_overloaded = :is_overloaded
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-ui-gpu-normal-1",
                    "normal_since": now_utc8(),
                    "is_normal": False,
                    "overload_since": now_utc8() - timedelta(seconds=120),
                    "is_overloaded": False,
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-normal-1"
        )
        gpu = worker["gpus"][0]
        self.assertIsNotNone(gpu["normal_since"])
        self.assertFalse(gpu["is_normal"])
        self.assertIsNotNone(gpu["overload_since"])
        self.assertGreaterEqual(int(gpu["overload_duration_sec"]), 100)
        self.assertFalse(gpu["is_overloaded"])

        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET used_memory_mb = :used_memory_mb,
                        utilization_percent = :utilization_percent,
                        process_count = :process_count,
                        active_processes = :active_processes,
                        overload_since = :overload_since,
                        normal_since = NULL,
                        is_overloaded = :is_overloaded,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-ui-gpu-overload-1",
                    "used_memory_mb": 120,
                    "utilization_percent": 31,
                    "process_count": 1,
                    "active_processes": json.dumps(
                        [
                            {
                                "pid": 9001,
                                "process_name": "python.exe",
                                "used_memory_mb": 120,
                                "type": "compute",
                            }
                        ]
                    ),
                    "overload_since": now_utc8(),
                    "is_overloaded": False,
                    "is_normal": False,
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-overload-1"
        )
        gpu = worker["gpus"][0]
        self.assertIsNotNone(gpu["overload_since"])
        self.assertFalse(gpu["is_overloaded"])

        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET overload_since = :overload_since,
                        is_overloaded = :is_overloaded
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-ui-gpu-overload-1",
                    "overload_since": now_utc8() - timedelta(seconds=31),
                    "is_overloaded": True,
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-overload-1"
        )
        gpu = worker["gpus"][0]
        self.assertTrue(gpu["is_overloaded"])
        self.assertGreaterEqual(int(gpu["overload_duration_sec"]), 30)

        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET used_memory_mb = :used_memory_mb,
                        utilization_percent = :utilization_percent,
                        process_count = :process_count,
                        active_processes = :active_processes,
                        overload_since = NULL,
                        normal_since = :normal_since,
                        is_overloaded = :is_overloaded,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-ui-gpu-overload-1",
                    "used_memory_mb": 90,
                    "utilization_percent": 20,
                    "process_count": 0,
                    "active_processes": json.dumps([]),
                    "normal_since": now_utc8(),
                    "is_overloaded": False,
                    "is_normal": False,
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-overload-1"
        )
        gpu = worker["gpus"][0]
        self.assertIsNotNone(gpu["normal_since"])
        self.assertFalse(gpu["is_normal"])
        self.assertIsNone(gpu["overload_since"])
        self.assertFalse(gpu["is_overloaded"])

        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE worker_gpus
                    SET normal_since = :normal_since,
                        is_normal = :is_normal
                    WHERE worker_id = (
                        SELECT id FROM workers WHERE worker_id = :worker_id
                    )
                    """
                ),
                {
                    "worker_id": "worker-ui-gpu-overload-1",
                    "normal_since": now_utc8() - timedelta(seconds=11),
                    "is_normal": True,
                },
            )
            db.commit()
        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item
            for item in overview.json()["data"]["workers"]
            if item.get("worker_id") == "worker-ui-gpu-overload-1"
        )
        gpu = worker["gpus"][0]
        self.assertTrue(gpu["is_normal"])
        self.assertGreaterEqual(int(gpu["normal_duration_sec"]), 10)

    def test_worker_poll_restores_offline_worker_to_online(self):
        reg = self.client.post(
            "/internal/v1/worker/register",
            json={
                "worker_id": "worker-ui-revive-1",
                "hostname": "host-ui-revive-1",
                "ip": "127.0.0.1",
                "max_concurrency": 1,
                "gpus": [],
            },
            headers=self.worker_headers,
        )
        self.assertEqual(reg.status_code, 200)
        stale_time = now_utc8() - timedelta(minutes=10)
        with self.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE workers
                    SET status = 'offline',
                        consecutive_timeout_count = 3,
                        last_heartbeat = :last_heartbeat
                    WHERE worker_id = :worker_id
                    """
                ),
                {"worker_id": "worker-ui-revive-1", "last_heartbeat": stale_time},
            )
            db.commit()

        poll = self.client.post(
            "/internal/v1/worker/poll",
            json={"worker_id": "worker-ui-revive-1"},
            headers=self.worker_headers,
        )
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()["data"]["code"], "NO_TASK")

        overview = self.client.get("/api/v1/scheduler/overview", params={"limit": 20})
        self.assertEqual(overview.status_code, 200)
        worker = next(
            item for item in overview.json()["data"]["workers"] if item.get("worker_id") == "worker-ui-revive-1"
        )
        self.assertEqual(worker["status"], "online")
        self.assertEqual(int(worker["heartbeat_delay_sec"]), 0)


class StageBSsoAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._env_keys = (
            "STORAGE_FILE_MODEL_ROOT",
            "STORAGE_FILE_INPUT_ROOT",
            "DB_DSN",
            "WORKER_TOKEN",
            "AUTH_MODE",
            "AUTH_ALLOW_HEADER_FALLBACK",
            "AUTH_SESSION_SECRET",
            "SSO_BASE_URL",
            "SSO_CLIENT_ID",
            "SSO_CLIENT_SECRET",
        )
        cls._old_env = {key: os.environ.get(key) for key in cls._env_keys}
        cls._tmpdir_path = Path(tempfile.mkdtemp())
        source_db = Path(__file__).resolve().parents[2] / "comfyui.db"
        cls._test_db_path = cls._tmpdir_path / "test_stage_b_sso.db"
        shutil.copy2(source_db, cls._test_db_path)
        os.environ["STORAGE_FILE_MODEL_ROOT"] = (cls._tmpdir_path / "models").as_posix()
        os.environ["STORAGE_FILE_INPUT_ROOT"] = (cls._tmpdir_path / "proxy_inputs").as_posix()
        os.environ["DB_DSN"] = f"sqlite:///{cls._test_db_path.as_posix()}"
        os.environ["WORKER_TOKEN"] = ""
        os.environ["AUTH_MODE"] = "sso"
        os.environ["AUTH_ALLOW_HEADER_FALLBACK"] = "false"
        os.environ["AUTH_SESSION_SECRET"] = "stage-b-sso-secret"
        os.environ["SSO_BASE_URL"] = "https://sso.example.test"
        os.environ["SSO_CLIENT_ID"] = "stage-b-client"
        os.environ["SSO_CLIENT_SECRET"] = "stage-b-secret"
        get_settings.cache_clear()
        importlib.reload(importlib.import_module("master.app.core.auth_session"))
        importlib.reload(importlib.import_module("master.app.core.auth"))
        importlib.reload(importlib.import_module("master.app.api.v1.webapp"))
        db_session_module = importlib.import_module("master.app.db.session")
        cls.db_session_module = importlib.reload(db_session_module)
        main_module = importlib.import_module("master.app.main")
        cls.main_module = importlib.reload(main_module)
        cls.app = cls.main_module.create_app()
        cls.client = TestClient(cls.app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        cls.db_session_module.engine.dispose()
        shutil.rmtree(cls._tmpdir_path, ignore_errors=True)
        for key, value in cls._old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        get_settings.cache_clear()

    def setUp(self) -> None:
        self.client.cookies.clear()

    def test_sso_login_callback_sets_cookie_and_refreshes_profile(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        sso_settings.auth.AUTH_SESSION_SECRET = "stage-b-sso-secret"
        sso_settings.auth.SSO_BASE_URL = "https://sso.example.test"
        sso_settings.auth.SSO_CLIENT_ID = "stage-b-client"
        sso_settings.auth.SSO_CLIENT_SECRET = "stage-b-secret"

        def fake_get_auth_url(_, redirect_uri: str) -> dict:
            self.assertEqual(redirect_uri, "http://testserver/api/v1/auth/sso/callback")
            return {
                "data": {
                    "auth_url": "https://sso.example.test/sso/login?client_id=stage-b-client&state=sso-state-1",
                    "state": "sso-state-1",
                }
            }

        def fake_exchange_code(_, code: str, redirect_uri: str | None = None) -> dict:
            self.assertEqual(code, "sso-code-1")
            self.assertEqual(redirect_uri, "http://testserver/api/v1/auth/sso/callback")
            return {
                "data": {
                    "accessToken": "access-token-1",
                    "sessionId": "session-1",
                    "user": {
                        "userId": "sso-user-1",
                        "username": "Token Name",
                        "roles": ["ROLE_EDITOR"],
                    },
                }
            }

        def fake_get_session(_, session_id: str, access_token: str | None = None, use_cache: bool = True) -> dict:
            self.assertEqual(session_id, "session-1")
            self.assertEqual(access_token, "access-token-1")
            if use_cache:
                return {
                    "data": {
                        "user": {
                            "user_id": "sso-user-1",
                            "username": "Session Name",
                            "roles": ["ROLE_EDITOR"],
                            "permissions": ["comfy_master:create"],
                        }
                    }
                }
            return {
                "data": {
                    "user": {
                        "user_id": "sso-user-1",
                        "username": "Session Name",
                        "roles": ["ROLE_EDITOR"],
                        "permissions": ["comfy_master:create"],
                    }
                }
            }

        def fake_register_client_session(_, session_id: str) -> dict:
            self.assertEqual(session_id, "session-1")
            return {"message": "Client registered successfully"}

        def fake_logout_session(_, session_id: str) -> dict:
            self.assertEqual(session_id, "session-1")
            return {"success": True}

        with (
            patch("master.app.api.v1.webapp.get_settings", return_value=sso_settings),
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.core.auth_session.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch(
                "master.app.services.external_auth.ExternalAuthService.get_auth_url",
                autospec=True,
                side_effect=fake_get_auth_url,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.exchange_code",
                autospec=True,
                side_effect=fake_exchange_code,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.get_session",
                autospec=True,
                side_effect=fake_get_session,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.register_client_session",
                autospec=True,
                side_effect=fake_register_client_session,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.logout_session",
                autospec=True,
                side_effect=fake_logout_session,
            ),
        ):
            login_resp = self.client.get(
                "/api/v1/auth/sso/login",
                params={"redirect_path": "/api/v1/webapp/manage-page"},
                follow_redirects=False,
            )
            self.assertEqual(login_resp.status_code, 302)
            login_url = login_resp.headers["location"]
            parsed_login_url = urlparse(login_url)
            self.assertEqual(parsed_login_url.scheme, "https")
            self.assertEqual(parsed_login_url.netloc, "sso.example.test")
            self.assertEqual(parsed_login_url.path, "/sso/login")
            login_query = parse_qs(parsed_login_url.query)
            self.assertEqual(login_query["client_id"], ["stage-b-client"])
            self.assertEqual(login_query["state"], ["sso-state-1"])
            callback_resp = self.client.get(
                "/api/v1/auth/sso/callback",
                params={"code": "sso-code-1", "state": login_query["state"][0]},
                follow_redirects=False,
            )
            self.assertEqual(callback_resp.status_code, 302)
            self.assertEqual(callback_resp.headers["location"], "/api/v1/webapp/manage-page")
            self.assertIn("COMFY_MASTER_SESSION", callback_resp.headers.get("set-cookie", ""))
            me_resp = self.client.get("/api/v1/auth/me")
            self.assertEqual(me_resp.status_code, 200)
            profile = me_resp.json()["data"]
            self.assertEqual(profile["user_id"], "sso-user-1")
            self.assertEqual(profile["username"], "Session Name")
            self.assertEqual(profile["auth_source"], "sso")
            self.assertEqual(profile["session_id"], "session-1")
            self.assertEqual(profile["roles"], ["ROLE_EDITOR"])
            self.assertEqual(
                sorted(profile["permissions"]),
                ["comfy_master:create"],
            )
            logout_resp = self.client.get("/api/v1/auth/logout", follow_redirects=False)
            self.assertEqual(logout_resp.status_code, 200)
            set_cookie_headers = logout_resp.headers.get_list("set-cookie")
            self.assertTrue(any("COMFY_MASTER_SESSION=" in item and "Max-Age=0" in item for item in set_cookie_headers))
            me_after_logout = self.client.get("/api/v1/auth/me")
            self.assertEqual(me_after_logout.status_code, 401)

    def test_logout_clears_identity_cookies(self):
        self.client.cookies.set("COMFY_MASTER_SESSION", "v-session")
        self.client.cookies.set("sessionId", "v-session-id")
        self.client.cookies.set("token", "v-token")
        self.client.cookies.set("rememberMe", "v-remember")
        resp = self.client.get("/api/v1/auth/logout", follow_redirects=False)
        self.assertEqual(resp.status_code, 200)
        set_cookie_headers = resp.headers.get_list("set-cookie")
        self.assertTrue(any("COMFY_MASTER_SESSION=" in item and "Max-Age=0" in item for item in set_cookie_headers))
        self.assertTrue(any("sessionId=" in item and "Max-Age=0" in item for item in set_cookie_headers))
        self.assertTrue(any("token=" in item and "Max-Age=0" in item for item in set_cookie_headers))
        self.assertTrue(any("rememberMe=" in item and "Max-Age=0" in item for item in set_cookie_headers))
        self.assertTrue(
            all("HttpOnly" in item and "Secure" in item and "SameSite=lax" in item for item in set_cookie_headers)
        )

    def test_logout_returns_sso_logout_url(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.SSO_BASE_URL = "https://sso.example.test"
        sso_settings.auth.SSO_CLIENT_ID = "stage-b-client"
        with patch("master.app.api.v1.auth_routes.get_settings", return_value=sso_settings):
            resp = self.client.get(
                "/api/v1/auth/logout?redirect_path=/api/v1/webapp/login-page%3Flogged_out%3D1",
                follow_redirects=False,
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json().get("data", {})
        logout_url = str(data.get("sso_logout_url") or "")
        self.assertTrue(logout_url.startswith("https://sso.example.test/sso/logout?"))
        self.assertIn("client_id=stage-b-client", logout_url)
        self.assertIn("post_logout_redirect_uri=", logout_url)
        self.assertIn("logged_out%3D1", logout_url)

    def test_unauthenticated_access_is_blocked_when_header_fallback_disabled(self):
        settings = get_settings()
        settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        settings.auth.AUTH_MODE = "sso"
        self.client.cookies.clear()
        create_resp = self.client.post(
            "/api/v1/webapp",
            json={"name": "NeedAuth", "webapp_id": "wa-need-auth", "workflow_json": {"nodes": [{"id": 1}]}}
        )
        self.assertEqual(create_resp.status_code, 401)

    def test_bearer_api_token_authenticates_me_endpoint(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        self.client.cookies.clear()

        def fake_validate_api_token(_, api_token: str, use_cache: bool = True) -> dict:
            self.assertEqual(api_token, "upm-token-1")
            self.assertTrue(use_cache)
            return {
                "active": True,
                "user_id": "api-user-1",
                "username": "API User",
                "roles": ["ROLE_EDITOR"],
                "permissions": ["comfy_master:execute"],
            }

        with (
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch(
                "master.app.services.external_auth.ExternalAuthService.validate_api_token",
                autospec=True,
                side_effect=fake_validate_api_token,
            ),
        ):
            me_resp = self.client.get(
                "/api/v1/auth/me",
                headers={"Authorization": "Bearer upm-token-1"},
            )
            self.assertEqual(me_resp.status_code, 200)
            profile = me_resp.json()["data"]
            self.assertEqual(profile["user_id"], "api-user-1")
            self.assertEqual(profile["username"], "API User")
            self.assertEqual(profile["roles"], ["ROLE_EDITOR"])
            self.assertEqual(profile["permissions"], ["comfy_master:execute"])

    def test_bearer_api_token_can_access_permission_protected_endpoint(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        self.client.cookies.clear()

        def fake_validate_api_token(_, api_token: str, use_cache: bool = True) -> dict:
            self.assertEqual(api_token, "upm-token-create-1")
            self.assertTrue(use_cache)
            return {
                "active": True,
                "user_id": "api-admin-1",
                "username": "API Admin",
                "roles": ["ROLE_EDITOR"],
                "permissions": ["comfy_master:create"],
            }

        with (
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch(
                "master.app.services.external_auth.ExternalAuthService.validate_api_token",
                autospec=True,
                side_effect=fake_validate_api_token,
            ),
        ):
            create_resp = self.client.post(
                "/api/v1/webapp",
                json={
                    "name": "Bearer Create",
                    "webapp_id": "wa-bearer-create-1",
                    "workflow_json": {"nodes": [{"id": 1, "inputs": {"prompt": "hello"}}]},
                },
                headers={"Authorization": "Bearer upm-token-create-1"},
            )
            self.assertEqual(create_resp.status_code, 200)
            self.assertEqual(create_resp.json()["data"]["webapp_id"], "wa-bearer-create-1")

    def test_bearer_api_token_can_query_task_endpoint(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        self.client.cookies.clear()

        submit = self.client.post(
            "/api/v1/task",
            json={"client_request_id": "req-bearer-task-1", "priority": 1, "workflow_json": {"nodes": [{"id": 91}]}},
        )
        self.assertEqual(submit.status_code, 200)
        task_id = submit.json()["data"]["task_id"]

        with self.db_session_module.SessionLocal() as db:
            db.execute(
                text(
                    """
                    UPDATE tasks
                    SET submitted_by_user_id = 'api-user-2',
                        submitted_by_permissions = :permissions
                    WHERE id = :task_id
                    """
                ),
                {
                    "task_id": int(task_id),
                    "permissions": json.dumps(["comfy_master:execute"]),
                },
            )
            db.commit()

        def fake_validate_api_token(_, api_token: str, use_cache: bool = True) -> dict:
            self.assertEqual(api_token, "upm-token-task-1")
            self.assertTrue(use_cache)
            return {
                "active": True,
                "user_id": "api-user-2",
                "username": "API Task User",
                "roles": ["ROLE_EDITOR"],
                "permissions": ["comfy_master:execute"],
            }

        with (
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch(
                "master.app.services.external_auth.ExternalAuthService.validate_api_token",
                autospec=True,
                side_effect=fake_validate_api_token,
            ),
        ):
            task_resp = self.client.get(
                f"/api/v1/task/{task_id}",
                headers={"Authorization": "Bearer upm-token-task-1"},
            )
            self.assertEqual(task_resp.status_code, 200)
            self.assertEqual(str(task_resp.json()["data"]["task_id"]), str(task_id))

    def test_sso_me_retries_after_registering_client_session(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        sso_settings.auth.AUTH_SESSION_SECRET = "stage-b-sso-secret"

        session_payload = {
            "user_id": "retry-user-1",
            "username": "Retry User",
            "user_role": "user",
            "user_token": "",
            "auth_source": "sso",
            "session_id": "retry-session-1",
            "roles": ["ROLE_EDITOR"],
            "permissions": ["comfy_master:create"],
        }
        self.client.cookies.set("COMFY_MASTER_SESSION", "placeholder")

        call_state = {"count": 0}

        def fake_get_session(_, session_id: str, access_token: str | None = None, use_cache: bool = True) -> dict:
            self.assertEqual(session_id, "retry-session-1")
            call_state["count"] += 1
            if call_state["count"] == 1:
                raise AppError(
                    code="AUTH_UPSTREAM_ERROR",
                    message='{"error":"Client not bound to this session"}',
                    status_code=502,
                )
            return {
                "data": {
                    "user": {
                        "userId": "retry-user-1",
                        "username": "Retry User",
                        "roles": ["ROLE_EDITOR"],
                        "permissions": ["comfy_master:create", "comfy_master:execute"],
                    }
                }
            }

        def fake_register_client_session(_, session_id: str) -> dict:
            self.assertEqual(session_id, "retry-session-1")
            return {"message": "Client registered successfully"}

        with (
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.core.auth_session.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch("master.app.core.auth.decode_session", return_value=session_payload),
            patch(
                "master.app.services.external_auth.ExternalAuthService.get_session",
                autospec=True,
                side_effect=fake_get_session,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.register_client_session",
                autospec=True,
                side_effect=fake_register_client_session,
            ),
        ):
            me_resp = self.client.get("/api/v1/auth/me")
            self.assertEqual(me_resp.status_code, 200)
            profile = me_resp.json()["data"]
            self.assertEqual(profile["user_id"], "retry-user-1")
            self.assertEqual(
                sorted(profile["permissions"]),
                ["comfy_master:create", "comfy_master:execute"],
            )

    def test_sso_callback_keeps_redirecting_when_session_enrichment_fails(self):
        sso_settings = get_settings()
        sso_settings.auth.AUTH_MODE = "sso"
        sso_settings.auth.AUTH_ALLOW_HEADER_FALLBACK = False
        sso_settings.auth.AUTH_SESSION_SECRET = "stage-b-sso-secret"
        sso_settings.auth.SSO_BASE_URL = "https://sso.example.test"
        sso_settings.auth.SSO_CLIENT_ID = "stage-b-client"

        def fake_get_auth_url(_, redirect_uri: str) -> dict:
            self.assertEqual(redirect_uri, "http://testserver/api/v1/auth/sso/callback")
            return {
                "data": {
                    "auth_url": "https://sso.example.test/sso/login?client_id=stage-b-client&state=sso-state-2",
                    "state": "sso-state-2",
                }
            }

        def fake_exchange_code(_, code: str, redirect_uri: str | None = None) -> dict:
            self.assertEqual(code, "sso-code-2")
            self.assertEqual(redirect_uri, "http://testserver/api/v1/auth/sso/callback")
            return {
                "data": {
                    "sessionId": "session-2",
                    "user": {
                        "userId": "sso-user-2",
                        "username": "Token Only User",
                        "roles": ["ROLE_EDITOR"],
                    },
                }
            }

        def fake_register_client_session(_, session_id: str) -> dict:
            self.assertEqual(session_id, "session-2")
            raise AppError(code="AUTH_UPSTREAM_ERROR", message="HTTP Error 403: ", status_code=502)

        def fake_get_session(_, session_id: str, access_token: str | None = None, use_cache: bool = True) -> dict:
            self.assertEqual(session_id, "session-2")
            raise AppError(code="AUTH_UPSTREAM_ERROR", message="HTTP Error 403: ", status_code=502)

        with (
            patch("master.app.api.v1.webapp.get_settings", return_value=sso_settings),
            patch("master.app.core.auth.get_settings", return_value=sso_settings),
            patch("master.app.core.auth_session.get_settings", return_value=sso_settings),
            patch("master.app.services.external_auth.get_settings", return_value=sso_settings),
            patch(
                "master.app.services.external_auth.ExternalAuthService.get_auth_url",
                autospec=True,
                side_effect=fake_get_auth_url,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.exchange_code",
                autospec=True,
                side_effect=fake_exchange_code,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.register_client_session",
                autospec=True,
                side_effect=fake_register_client_session,
            ),
            patch(
                "master.app.services.external_auth.ExternalAuthService.get_session",
                autospec=True,
                side_effect=fake_get_session,
            ),
        ):
            login_resp = self.client.get(
                "/api/v1/auth/sso/login",
                params={"redirect_path": "/api/v1/webapp/manage-page"},
                follow_redirects=False,
            )
            callback_resp = self.client.get(
                "/api/v1/auth/sso/callback",
                params={"code": "sso-code-2", "state": "sso-state-2"},
                follow_redirects=False,
            )
            self.assertEqual(login_resp.status_code, 302)
            self.assertEqual(callback_resp.status_code, 302)
            self.assertEqual(callback_resp.headers["location"], "/api/v1/webapp/manage-page")
            me_resp = self.client.get("/api/v1/auth/me")
            self.assertEqual(me_resp.status_code, 200)
            profile = me_resp.json()["data"]
            self.assertEqual(profile["user_id"], "sso-user-2")
            self.assertEqual(profile["username"], "Token Only User")
            self.assertEqual(profile["session_id"], "session-2")


if __name__ == "__main__":
    unittest.main()
