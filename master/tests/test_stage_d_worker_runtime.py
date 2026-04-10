import base64
import hashlib
import os
import subprocess
import tempfile
import unittest
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from shared.config.settings import get_settings
from worker.app.runtime import startup
from worker.app.runtime.startup import (
    _call_with_worker_reregister,
    _collect_gpus,
    _execute_one_task,
    _load_pynvml,
    _MasterClientError,
    _ModelCacheRuntime,
    _should_reregister_worker,
    _WebappBindingStore,
    _WorkerRuntimeStateStore,
)


class _FakeMasterClient:
    def __init__(self) -> None:
        self.download_calls: list[tuple[str, str]] = []
        self.reports: list[tuple[str, str, int | None]] = []

    def get_task_status(self, task_id: str) -> str | None:
        _ = task_id
        return "running"

    def report(
        self,
        *,
        worker_id: str,
        task_id: str,
        status: str,
        progress: int | None = None,
        outputs: list[dict] | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        node_errors: dict | None = None,
    ) -> None:
        _ = outputs
        _ = error_code
        _ = error_message
        _ = node_errors
        self.reports.append((worker_id, status, progress))
        _ = task_id

    def download_input_file(self, *, task_id: str, filename: str) -> bytes:
        self.download_calls.append((task_id, filename))
        return b"input-from-master"


class _FakeComfyClient:
    def __init__(self) -> None:
        self.restore_calls: list[tuple[str, str]] = []
        self.last_run_node_info: list[dict] = []

    def create_webapp(self, *, name: str, workflow: dict) -> str:
        _ = name
        _ = workflow
        return "runtime-webapp-1"

    def restore_file(self, *, file_content_b64: str, original_filename: str) -> str:
        self.restore_calls.append((file_content_b64, original_filename))
        return "restored-input.png"

    def run_webapp(self, *, webapp_id: str, node_info_list: list[dict], api_key: str) -> str:
        _ = webapp_id
        _ = api_key
        self.last_run_node_info = node_info_list
        return "remote-task-1"

    def get_task(self, *, task_id: str) -> dict | None:
        _ = task_id
        return {"status": "completed", "outputFiles": []}

    def cancel_task(self, *, task_id: str) -> None:
        _ = task_id

    def download_output_file(self, *, task_id: str, filename: str) -> bytes:
        _ = task_id
        _ = filename
        return b""


class StageDWorkerRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        cache_root = root / "cache"
        source_root = root / "source"
        file_server_root = root / "file_server"
        cache_root.mkdir(parents=True, exist_ok=True)
        source_root.mkdir(parents=True, exist_ok=True)
        file_server_root.mkdir(parents=True, exist_ok=True)
        os.environ["STORAGE_SHARED_ROOT"] = root.as_posix()
        os.environ["MODEL_CACHE_ROOT"] = cache_root.as_posix()
        os.environ["MODEL_CACHE_SOURCE_ROOT"] = source_root.as_posix()
        os.environ["STORAGE_FILE_SERVER_ROOT"] = file_server_root.as_posix()
        os.environ["STORAGE_MODE"] = "master_proxy"
        os.environ["WORKER_TOKEN"] = "worker-token-for-test"
        get_settings.cache_clear()
        settings = get_settings()
        settings.storage.STORAGE_SHARED_ROOT = root.as_posix()
        settings.storage.STORAGE_FILE_SERVER_ROOT = file_server_root.as_posix()
        settings.storage.STORAGE_MODE = "master_proxy"
        settings.worker.MODEL_CACHE_ROOT = cache_root.as_posix()
        settings.worker.MODEL_CACHE_SOURCE_ROOT = source_root.as_posix()
        self._state_store = _WorkerRuntimeStateStore(root / "runtime_state.sqlite3")

    def tearDown(self) -> None:
        get_settings.cache_clear()
        self._tmp.cleanup()

    def test_webapp_binding_is_persisted(self) -> None:
        store1 = _WebappBindingStore(self._state_store)
        store1.bind("wa-1", "runtime-1001")
        store2 = _WebappBindingStore(self._state_store)
        self.assertEqual(store2.get("wa-1"), "runtime-1001")

    def test_cache_index_restore_and_cold_cleanup(self) -> None:
        runtime1 = _ModelCacheRuntime(self._state_store)
        model_bytes = b"stage-d-cache-model"
        digest = hashlib.sha256(model_bytes).hexdigest()
        model_key = f"models/test-model.bin:{digest}"
        source_path = Path(os.environ["MODEL_CACHE_SOURCE_ROOT"]).joinpath(model_key.replace(":", "__"))
        source_path.parent.mkdir(parents=True, exist_ok=True)
        source_path.write_bytes(model_bytes)

        acquired = runtime1.prepare_for_task(
            task_id="task-1",
            workflow_json={"required_models": [model_key]},
        )
        self.assertEqual(acquired, [model_key])
        runtime1.release_after_task(task_id="task-1", model_keys=acquired)

        runtime2 = _ModelCacheRuntime(self._state_store)
        self.assertIn(model_key, runtime2._entries)
        runtime2._entries[model_key].expire_at_ts = 0.0
        runtime2._last_cold_cleanup_ts = 0.0
        removed = runtime2.cleanup_cold_entries()
        self.assertEqual(removed, 1)
        self.assertNotIn(model_key, runtime2._entries)
        cache_path = Path(os.environ["MODEL_CACHE_ROOT"]).joinpath(model_key)
        self.assertFalse(cache_path.exists())

    def test_collect_gpus_falls_back_to_nvidia_smi_when_pynvml_missing(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["nvidia-smi"],
            returncode=0,
            stdout="0, NVIDIA RTX 4090, 24564, 4096, 70, 66\n1, NVIDIA RTX 3090, 24576, 0, 0, N/A\n",
            stderr="",
        )
        with (
            patch.object(startup.importlib, "import_module", side_effect=ModuleNotFoundError("pynvml")),
            patch.object(startup.shutil, "which", return_value=r"C:\Windows\System32\nvidia-smi.exe"),
            patch.object(startup.subprocess, "run", return_value=completed),
        ):
            gpus = _collect_gpus()
        self.assertEqual(
            gpus,
            [
                {
                    "gpu_index": 0,
                    "gpu_name": "NVIDIA RTX 4090",
                    "total_memory_mb": 24564,
                    "used_memory_mb": 4096,
                    "utilization_percent": 70,
                    "temperature_c": 66,
                },
                {
                    "gpu_index": 1,
                    "gpu_name": "NVIDIA RTX 3090",
                    "total_memory_mb": 24576,
                    "used_memory_mb": 0,
                    "utilization_percent": 0,
                    "temperature_c": None,
                },
            ],
        )

    def test_load_pynvml_suppresses_deprecated_package_warning(self) -> None:
        fake_module = SimpleNamespace()

        def _fake_import_module(name: str):
            self.assertEqual(name, "pynvml")
            warnings.warn(
                "The pynvml package is deprecated. Please install nvidia-ml-py instead. "
                "If you did not install pynvml directly, please report this to the maintainers "
                "of the package that installed pynvml for you.",
                FutureWarning,
            )
            return fake_module

        with warnings.catch_warnings(record=True) as captured:
            warnings.simplefilter("always")
            with patch.object(startup.importlib, "import_module", side_effect=_fake_import_module):
                loaded = _load_pynvml()
        self.assertIs(loaded, fake_module)
        self.assertEqual(captured, [])

    def test_master_proxy_input_uses_http_pull(self) -> None:
        settings = get_settings()
        settings.storage.STORAGE_MODE = "master_proxy"
        runtime = _ModelCacheRuntime(self._state_store)
        bindings = _WebappBindingStore(self._state_store)
        fake_master = _FakeMasterClient()
        fake_comfy = _FakeComfyClient()

        _execute_one_task(
            master=fake_master,
            comfy=fake_comfy,
            worker_id="worker-1",
            task_id="task-http-pull",
            workflow_json={"nodes": [{"id": 1, "inputs": {"prompt": "hello"}}]},
            webapp_id="wa-http",
            webapp_node_info=[],
            input_files=[{"nodeId": "1", "fieldName": "image", "fileName": "input.png"}],
            comfy_api_key="",
            input_delivery_mode="restore_file_api",
            model_cache_runtime=runtime,
            webapp_bindings=bindings,
        )

        self.assertFalse(any(status == "failed" for _, status, _ in fake_master.reports))
        self.assertEqual(fake_master.download_calls, [("task-http-pull", "input.png")])
        self.assertEqual(len(fake_comfy.restore_calls), 1)
        self.assertTrue(any(row.get("fieldValue") == "restored-input.png" for row in fake_comfy.last_run_node_info))

    def test_inline_webapp_image_is_restored_and_cleaned_up(self) -> None:
        settings = get_settings()
        settings.storage.STORAGE_MODE = "master_proxy"
        settings.worker.DELETE_INPUT_FILES_AFTER_TASK = True
        runtime = _ModelCacheRuntime(self._state_store)
        bindings = _WebappBindingStore(self._state_store)
        fake_master = _FakeMasterClient()
        fake_comfy = _FakeComfyClient()

        _execute_one_task(
            master=fake_master,
            comfy=fake_comfy,
            worker_id="worker-1",
            task_id="task-inline-image",
            workflow_json={"nodes": [{"id": 1, "inputs": {"prompt": "hello"}}]},
            webapp_id="wa-inline",
            webapp_node_info=[
                {
                    "nodeId": "1",
                    "fieldName": "image",
                    "fieldType": "IMAGE",
                    "fieldValue": "resource.png",
                    "fileContent": base64.b64encode(b"inline-image-bytes").decode("utf-8"),
                    "originalFilename": "demo.png",
                }
            ],
            input_files=[],
            comfy_api_key="",
            input_delivery_mode="restore_file_api",
            model_cache_runtime=runtime,
            webapp_bindings=bindings,
        )

        self.assertEqual(fake_master.download_calls, [])
        self.assertEqual(len(fake_comfy.restore_calls), 1)
        self.assertEqual(fake_comfy.restore_calls[0][1], "demo.png")
        self.assertTrue(any(row.get("fieldValue") == "restored-input.png" for row in fake_comfy.last_run_node_info))
        input_dir = Path(os.environ["STORAGE_FILE_SERVER_ROOT"]).joinpath("proxy_inputs", "task-inline-image")
        self.assertFalse(input_dir.exists())

    def test_shared_mount_path_mode_uses_task_relative_input_path(self) -> None:
        settings = get_settings()
        settings.storage.STORAGE_MODE = "shared_mount"
        settings.worker.DELETE_INPUT_FILES_AFTER_TASK = True
        runtime = _ModelCacheRuntime(self._state_store)
        bindings = _WebappBindingStore(self._state_store)
        fake_master = _FakeMasterClient()
        fake_comfy = _FakeComfyClient()

        shared_input_dir = Path(os.environ["STORAGE_SHARED_ROOT"]).joinpath("inputs", "task-path-mount")
        shared_input_dir.mkdir(parents=True, exist_ok=True)
        shared_input_dir.joinpath("input.png").write_bytes(b"path-mount-image")

        _execute_one_task(
            master=fake_master,
            comfy=fake_comfy,
            worker_id="worker-1",
            task_id="task-path-mount",
            workflow_json={"nodes": [{"id": 1, "inputs": {"prompt": "hello"}}]},
            webapp_id="wa-path-mount",
            webapp_node_info=[],
            input_files=[{"nodeId": "1", "fieldName": "image", "fileName": "input.png"}],
            comfy_api_key="",
            input_delivery_mode="path_mount",
            model_cache_runtime=runtime,
            webapp_bindings=bindings,
        )

        self.assertEqual(fake_master.download_calls, [])
        self.assertEqual(fake_comfy.restore_calls, [])
        self.assertTrue(
            any(row.get("fieldValue") == "task-path-mount/input.png" for row in fake_comfy.last_run_node_info)
        )
        self.assertFalse(shared_input_dir.exists())

    def test_worker_missing_error_triggers_reregister_and_retry(self) -> None:
        call_count = 0
        register_calls = 0

        def action() -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise _MasterClientError(
                    action="heartbeat",
                    status=404,
                    error_code="WORKER_NOT_FOUND",
                    error_message="worker worker-1 not found",
                    raw=b'{"code":"WORKER_NOT_FOUND"}',
                )
            return "ok"

        def register_worker() -> None:
            nonlocal register_calls
            register_calls += 1

        result = _call_with_worker_reregister(action, register_worker)

        self.assertEqual(result, "ok")
        self.assertEqual(call_count, 2)
        self.assertEqual(register_calls, 1)

    def test_only_worker_missing_error_triggers_reregister(self) -> None:
        worker_missing = _MasterClientError(
            action="poll",
            status=404,
            error_code="WORKER_NOT_FOUND",
            error_message="worker worker-1 not found",
            raw=b"",
        )
        auth_failed = _MasterClientError(
            action="poll",
            status=401,
            error_code="AUTH_FAILED",
            error_message="invalid worker token",
            raw=b"",
        )

        self.assertTrue(_should_reregister_worker(worker_missing))
        self.assertFalse(_should_reregister_worker(auth_failed))
        self.assertFalse(_should_reregister_worker(RuntimeError("other")))


if __name__ == "__main__":
    unittest.main()
