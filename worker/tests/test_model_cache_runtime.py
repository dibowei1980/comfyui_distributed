import os

os.environ.setdefault("STORAGE_FILE_MODEL_ROOT", "./test_storage")
os.environ.setdefault("MASTER_URL", "http://localhost:8000")
os.environ.setdefault("WORKER_ID", "test-worker-1")

import json
import tempfile
from pathlib import Path
from unittest import mock


class MockComfyClient:
    def __init__(self, models_path: str | None = None):
        self._models_path = models_path

    def get_models_path(self) -> str | None:
        return self._models_path


class MockMasterClient:
    pass


class MockStateStore:
    def load_cache_entries(self):
        return []
    
    def upsert_cache_entry(self, entry, relative_path):
        pass
    
    def delete_cache_entry(self, model_key):
        pass


def create_model_cache_runtime(
    models_path: str | None = None,
    model_cache_root: str = "",
    storage_file_model_root: str = "",
    model_cache_source_root: str = "",
):
    from worker.app.runtime.startup import _ModelCacheRuntime
    
    with tempfile.TemporaryDirectory() as cache_dir:
        with mock.patch("worker.app.runtime.startup.get_settings") as mock_settings:
            mock_worker = mock.Mock()
            mock_worker.MODEL_CACHE_ROOT = model_cache_root or cache_dir
            mock_worker.MODEL_CACHE_MAX_GB = 20.0
            mock_worker.MODEL_CACHE_MAX_BYTES = 20 * 1024 * 1024 * 1024
            mock_worker.MODEL_CACHE_HIGH_WATERMARK = 0.85
            mock_worker.MODEL_CACHE_LOW_WATERMARK = 0.7
            mock_worker.MODEL_CACHE_DEFAULT_TTL_SEC = 86400
            mock_worker.MODEL_DOWNLOAD_MAX_RETRY = 2
            mock_worker.MODEL_CACHE_SOURCE_ROOT = model_cache_source_root
            
            mock_storage = mock.Mock()
            mock_storage.STORAGE_FILE_MODEL_ROOT = storage_file_model_root
            
            mock_settings.return_value.worker = mock_worker
            mock_settings.return_value.storage = mock_storage
            
            comfy_client = MockComfyClient(models_path)
            master_client = MockMasterClient()
            state_store = MockStateStore()
            
            runtime = _ModelCacheRuntime(
                state_store=state_store,
                hash_index=None,
                comfy_client=comfy_client,
                master_client=master_client,
            )
            return runtime


def test_needs_cache_returns_true_when_no_master_signature():
    with tempfile.TemporaryDirectory() as tmpdir:
        runtime = create_model_cache_runtime(models_path=tmpdir)
        runtime.set_master_signature(None)
        
        assert runtime.needs_cache() is True


def test_needs_cache_returns_true_when_local_lock_missing():
    with tempfile.TemporaryDirectory() as tmpdir:
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        
        assert runtime.needs_cache() is True


def test_needs_cache_returns_true_when_signature_mismatch():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        local_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:different",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(local_sig, f)
        
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        
        assert runtime.needs_cache() is True


def test_needs_cache_returns_true_when_master_id_mismatch():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        local_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(local_sig, f)
        
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-002",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        
        assert runtime.needs_cache() is True


def test_needs_cache_returns_false_when_shared_storage():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        shared_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(shared_sig, f)
        
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        
        assert runtime.needs_cache() is False


def test_check_shared_storage_caches_result():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        shared_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(shared_sig, f)
        
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        
        assert runtime._check_shared_storage() is True
        
        lock_file.unlink()
        
        assert runtime._check_shared_storage() is True


def test_set_master_signature_resets_cache():
    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        shared_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(shared_sig, f)
        
        runtime = create_model_cache_runtime(models_path=tmpdir)
        
        master_sig = {
            "version": 1,
            "master_id": "master-001",
            "signature": "sha256:abc123",
        }
        runtime.set_master_signature(master_sig)
        assert runtime.needs_cache() is False
        
        new_master_sig = {
            "version": 1,
            "master_id": "master-002",
            "signature": "sha256:different",
        }
        runtime.set_master_signature(new_master_sig)
        assert runtime.needs_cache() is True


def test_needs_cache_when_comfy_client_none():
    runtime = create_model_cache_runtime(models_path=None)
    runtime._comfy_client = None
    
    master_sig = {
        "version": 1,
        "master_id": "master-001",
        "signature": "sha256:abc123",
    }
    runtime.set_master_signature(master_sig)
    
    assert runtime.needs_cache() is True


def test_needs_cache_when_models_path_empty():
    runtime = create_model_cache_runtime(models_path="")
    
    master_sig = {
        "version": 1,
        "master_id": "master-001",
        "signature": "sha256:abc123",
    }
    runtime.set_master_signature(master_sig)
    
    assert runtime.needs_cache() is True
