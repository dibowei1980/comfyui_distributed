import os

os.environ.setdefault("STORAGE_FILE_MODEL_ROOT", "./test_storage")
os.environ.setdefault("MASTER_URL", "http://localhost:8000")
os.environ.setdefault("WORKER_ID", "test-worker-1")

import hashlib
import json
import tempfile
from pathlib import Path
from unittest import mock

import pytest


def _force_release_lock():
    try:
        import master.app.utils.model_storage_signature as sig_module
        if hasattr(sig_module, "_lock_instance") and sig_module._lock_instance is not None:
            sig_module._lock_instance.release()
            sig_module._lock_instance = None
    except Exception:
        pass


@pytest.fixture(autouse=True)
def reset_lock_state():
    _force_release_lock()
    yield
    _force_release_lock()


def test_normalize_root():
    from shared.storage.directory_lock import DirectoryLock

    lock = DirectoryLock(directory="/data/models", lock_filename="test.json", master_id="test")
    with tempfile.TemporaryDirectory() as tmpdir:
        normalized = lock._normalize_path(tmpdir)
        assert os.path.isabs(normalized)
        assert Path(normalized).exists()


def test_compute_storage_signature_stable():
    from shared.storage.directory_lock import DirectoryLock

    lock = DirectoryLock(directory="/data/models", lock_filename="test.json", master_id="test")
    sig1 = lock.compute_signature("/data/models")
    sig2 = lock.compute_signature("/data/models")
    assert sig1 == sig2
    assert sig1.startswith("sha256:")

    expected = hashlib.sha256()
    expected.update(lock._normalize_path("/data/models").encode("utf-8"))
    assert sig1 == f"sha256:{expected.hexdigest()}"


def test_compute_storage_signature_different_paths():
    from shared.storage.directory_lock import DirectoryLock

    lock = DirectoryLock(directory="/data/models", lock_filename="test.json", master_id="test")
    sig1 = lock.compute_signature("/data/models1")
    sig2 = lock.compute_signature("/data/models2")
    assert sig1 != sig2


def test_compute_storage_signature_same_path_same_signature():
    from shared.storage.directory_lock import DirectoryLock

    lock = DirectoryLock(directory="/data/models", lock_filename="test.json", master_id="test")
    sig1 = lock.compute_signature("/data/models")
    sig2 = lock.compute_signature("/data/models")
    assert sig1 == sig2


def test_get_master_id_from_env():
    from master.app.utils.model_storage_signature import get_master_id

    with mock.patch.dict(os.environ, {"MASTER_ID": "test-master-123"}):
        master_id = get_master_id()
        assert master_id == "test-master-123"


def test_get_master_id_generates_unique():
    from master.app.utils.model_storage_signature import get_master_id

    with mock.patch.dict(os.environ, {"MASTER_ID": ""}, clear=True):
        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.app.MASTER_ID = ""
            mock_get_settings.return_value = mock_settings

            generated_id = get_master_id()
            assert generated_id.startswith("master-")


def test_build_model_storage_signature():
    from master.app.utils.model_storage_signature import build_model_storage_signature

    with tempfile.TemporaryDirectory() as tmpdir:
        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "test-master-456"
            mock_get_settings.return_value = mock_settings

            payload = build_model_storage_signature()

            assert payload is not None
            assert payload["version"] == 1
            assert payload["master_id"] == "test-master-456"
            assert payload["storage_root"] == tmpdir
            assert payload["storage_root_realpath"] == str(Path(tmpdir).resolve())
            assert payload["signature"].startswith("sha256:")


def test_build_model_storage_signature_no_model_root():
    from master.app.utils.model_storage_signature import build_model_storage_signature

    with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
        mock_settings = mock.Mock()
        mock_settings.storage.STORAGE_FILE_MODEL_ROOT = ""
        mock_get_settings.return_value = mock_settings

        payload = build_model_storage_signature()
        assert payload is None


def test_write_model_storage_lock():
    from master.app.utils.model_storage_signature import (
        release_lock,
        write_model_storage_lock,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "test-master-456"
            mock_get_settings.return_value = mock_settings

            payload = write_model_storage_lock()

            assert payload is not None
            assert payload["version"] == 1
            assert payload["master_id"] == "test-master-456"

            lock_file = Path(tmpdir) / ".master_model_lock.json"
            assert lock_file.exists()

            with open(lock_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
            assert saved["master_id"] == "test-master-456"

            release_lock()


def test_write_model_storage_lock_creates_directory():
    from master.app.utils.model_storage_signature import (
        release_lock,
        write_model_storage_lock,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        model_root = Path(tmpdir) / "models"
        assert not model_root.exists()

        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = str(model_root)
            mock_settings.app.MASTER_ID = "test-master-456"
            mock_get_settings.return_value = mock_settings

            payload = write_model_storage_lock()

            assert payload is not None
            assert model_root.exists()

            release_lock()


def test_read_model_storage_lock_existing():
    from master.app.utils.model_storage_signature import (
        read_model_storage_lock,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        existing_data = {
            "version": 1,
            "master_id": "existing-master",
            "storage_root": tmpdir,
            "storage_root_realpath": str(Path(tmpdir).resolve()),
            "created_at": "2026-01-01T00:00:00+08:00",
            "signature": "sha256:existing",
        }
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(existing_data, f)

        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "test-master-456"
            mock_get_settings.return_value = mock_settings

            result = read_model_storage_lock()

            assert result is not None
            assert result["master_id"] == "existing-master"
            assert result["signature"] == "sha256:existing"


def test_read_model_storage_lock_missing_creates_new():
    from master.app.utils.model_storage_signature import (
        read_model_storage_lock,
        release_lock,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "new-master"
            mock_get_settings.return_value = mock_settings

            result = read_model_storage_lock()

            assert result is not None
            assert result["master_id"] == "new-master"

            release_lock()


def test_signature_content_matches():
    from shared.storage.directory_lock import DirectoryLock

    lock = DirectoryLock(directory="/data/models", lock_filename="test.json", master_id="test")
    sig = lock.compute_signature("/data/models")

    expected = hashlib.sha256()
    expected.update(lock._normalize_path("/data/models").encode("utf-8"))

    assert sig == f"sha256:{expected.hexdigest()}"


def test_release_lock():
    from master.app.utils.model_storage_signature import release_lock

    release_lock()


def test_write_model_storage_lock_overwrites_existing():
    from master.app.utils.model_storage_signature import (
        release_lock,
        write_model_storage_lock,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / ".master_model_lock.json"
        old_data = {
            "version": 1,
            "master_id": "old-master",
            "storage_root": tmpdir,
            "storage_root_realpath": str(Path(tmpdir).resolve()),
            "created_at": "2025-01-01T00:00:00+08:00",
            "signature": "sha256:old",
        }
        with open(lock_file, "w", encoding="utf-8") as f:
            json.dump(old_data, f)

        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "new-master"
            mock_get_settings.return_value = mock_settings

            payload = write_model_storage_lock()

            assert payload is not None
            assert payload["master_id"] == "new-master"

            with open(lock_file, "r", encoding="utf-8") as f:
                saved = json.load(f)
            assert saved["master_id"] == "new-master"

            release_lock()


def test_write_model_storage_lock_locks_file():
    from master.app.utils.model_storage_signature import (
        release_lock,
        write_model_storage_lock,
    )

    LOCK_FILE_NAME = ".master_model_lock.json"

    import master.app.utils.model_storage_signature as sig_module

    with tempfile.TemporaryDirectory() as tmpdir:
        lock_file = Path(tmpdir) / LOCK_FILE_NAME

        with mock.patch("master.app.utils.model_storage_signature.get_settings") as mock_get_settings:
            mock_settings = mock.Mock()
            mock_settings.storage.STORAGE_FILE_MODEL_ROOT = tmpdir
            mock_settings.app.MASTER_ID = "lock-test"
            mock_get_settings.return_value = mock_settings

            sig_module._lock_instance = None

            payload = write_model_storage_lock()

            assert payload is not None
            assert lock_file.exists()

            release_lock()
