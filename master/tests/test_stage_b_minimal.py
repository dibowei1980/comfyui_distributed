import importlib
import os
import tempfile
import unittest
from pathlib import Path

from master.app.core.auth import hash_worker_token, verify_worker_token_hash
from master.app.services.webapp_mapping_rebuilder import WorkflowOverrideApplier
from shared.config.settings import DbSettings, get_settings


class StageBMinimalTests(unittest.TestCase):
    """Stage B 最小化测试，聚焦路由装配、字段覆写与鉴权基础能力。"""

    def test_main_routes_include_stage_b_endpoints(self):
        """验证主应用已挂载 Stage B 关键 API 路由。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            os.environ["STORAGE_FILE_MODEL_ROOT"] = tmpdir
            os.environ["STORAGE_FILE_INPUT_ROOT"] = tmpdir
            get_settings.cache_clear()
            main_module = importlib.import_module("master.app.main")
            main_module = importlib.reload(main_module)
            app = main_module.create_app()
            paths = {route.path for route in app.routes if hasattr(route, "path")}
            self.assertIn("/api/v1/task", paths)
            self.assertIn("/api/v1/webapp", paths)
            self.assertIn("/api/v1/webapp/{webapp_id}/task", paths)
            self.assertIn("/api/v1/resource/upload", paths)
            self.assertIn("/internal/v1/worker/register", paths)
            self.assertIn("/internal/v1/worker/poll", paths)

    def test_override_applier_collects_node_errors(self):
        """验证工作流覆写器可在更新成功同时收集节点级参数错误。"""
        applier = WorkflowOverrideApplier()
        workflow = {"nodes": [{"id": 1, "inputs": {"prompt": "old", "mode": "a"}}]}
        node_info_list = [
            {"nodeId": "1", "fieldName": "prompt", "fieldType": "STRING", "fieldValue": "new"},
            {"nodeId": "1", "fieldName": "mode", "fieldType": "COMBO", "fieldValue": "x", "fieldData": ["a", "b"]},
            {"nodeId": "404", "fieldName": "prompt", "fieldType": "STRING", "fieldValue": "x"},
            {"nodeId": "1", "fieldName": "img", "fieldType": "IMAGE", "fieldValue": "../a.png"},
        ]
        updated, node_errors = applier.apply_with_node_errors(workflow, node_info_list)
        self.assertEqual(updated["nodes"][0]["inputs"]["prompt"], "new")
        self.assertIn("1:mode", node_errors)
        self.assertIn("404:prompt", node_errors)
        self.assertIn("1:img", node_errors)

    def test_worker_token_hash_verify(self):
        """验证 Worker Token 哈希校验正确性（正确口令通过，错误口令失败）。"""
        token = "stage-b-secret"
        token_hash = hash_worker_token(token)
        self.assertTrue(verify_worker_token_hash(token, token_hash))
        self.assertFalse(verify_worker_token_hash("wrong", token_hash))

    def test_relative_sqlite_dsn_is_resolved_from_project_root(self):
        settings = DbSettings(DB_DSN="sqlite:///comfyui.db")
        expected = (Path(__file__).resolve().parents[2] / "comfyui.db").resolve().as_posix()
        self.assertEqual(settings.DB_DSN, f"sqlite:///{expected}")


if __name__ == "__main__":
    unittest.main()
