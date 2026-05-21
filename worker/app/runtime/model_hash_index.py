import hashlib
import logging
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("worker.model_hash_index")


@dataclass
class ModelHashEntry:
    file_hash: str
    relative_dir: str
    model_name: str
    local_path: Path
    size_bytes: int
    last_verified_at: datetime | None


class ModelHashIndex:
    def __init__(self, db_path: Path, cache_root: Path) -> None:
        self._db_path = db_path
        self._cache_root = cache_root
        self._lock = threading.Lock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path.as_posix())
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS worker_model_hash_index (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        file_hash TEXT NOT NULL UNIQUE,
                        relative_dir TEXT NOT NULL,
                        model_name TEXT NOT NULL,
                        local_path TEXT NOT NULL,
                        size_bytes INTEGER NOT NULL,
                        last_verified_at TEXT,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_worker_model_name UNIQUE (model_name)
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_worker_model_hash ON worker_model_hash_index(file_hash)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_worker_model_name ON worker_model_hash_index(model_name)"
                )
                conn.commit()

    def get_by_hash(self, file_hash: str) -> ModelHashEntry | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT file_hash, relative_dir, model_name, local_path, size_bytes, last_verified_at
                    FROM worker_model_hash_index
                    WHERE file_hash = ?
                    """,
                    (file_hash,),
                ).fetchone()
        if row is None:
            return None
        return self._row_to_entry(row)

    def get_by_name(self, model_name: str) -> ModelHashEntry | None:
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT file_hash, relative_dir, model_name, local_path, size_bytes, last_verified_at
                    FROM worker_model_hash_index
                    WHERE model_name = ?
                    """,
                    (model_name,),
                ).fetchone()
        if row is None:
            return None
        return self._row_to_entry(row)

    def _row_to_entry(self, row: sqlite3.Row) -> ModelHashEntry:
        last_verified_at: datetime | None = None
        if row["last_verified_at"]:
            try:
                last_verified_at = datetime.fromisoformat(row["last_verified_at"])
            except Exception:
                pass
        return ModelHashEntry(
            file_hash=str(row["file_hash"]),
            relative_dir=str(row["relative_dir"]),
            model_name=str(row["model_name"]),
            local_path=Path(row["local_path"]),
            size_bytes=int(row["size_bytes"] or 0),
            last_verified_at=last_verified_at,
        )

    def upsert(
        self,
        file_hash: str,
        relative_dir: str,
        model_name: str,
        local_path: Path,
        size_bytes: int,
    ) -> None:
        now_iso = datetime.now().isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO worker_model_hash_index(
                        file_hash, relative_dir, model_name, local_path, size_bytes, last_verified_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(file_hash)
                    DO UPDATE SET
                        relative_dir=excluded.relative_dir,
                        model_name=excluded.model_name,
                        local_path=excluded.local_path,
                        size_bytes=excluded.size_bytes,
                        last_verified_at=excluded.last_verified_at,
                        updated_at=excluded.updated_at
                    """,
                    (file_hash, relative_dir, model_name, str(local_path), size_bytes, now_iso, now_iso),
                )
                conn.commit()

    def delete_by_hash(self, file_hash: str) -> bool:
        with self._lock:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM worker_model_hash_index WHERE file_hash = ?",
                    (file_hash,),
                )
                conn.commit()
                return cursor.rowcount > 0

    def delete_by_name(self, model_name: str) -> bool:
        with self._lock:
            with self._connect() as conn:
                cursor = conn.execute(
                    "DELETE FROM worker_model_hash_index WHERE model_name = ?",
                    (model_name,),
                )
                conn.commit()
                return cursor.rowcount > 0

    def list_all(self, limit: int = 1000, offset: int = 0) -> list[ModelHashEntry]:
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT file_hash, relative_dir, model_name, local_path, size_bytes, last_verified_at
                    FROM worker_model_hash_index
                    ORDER BY created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def verify_entry(self, file_hash: str) -> bool:
        entry = self.get_by_hash(file_hash)
        if entry is None:
            return False
        if not entry.local_path.exists():
            return False
        actual_hash = self.calculate_file_hash(entry.local_path)
        if actual_hash != file_hash:
            return False
        now_iso = datetime.now().isoformat()
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE worker_model_hash_index
                    SET last_verified_at = ?, updated_at = ?
                    WHERE file_hash = ?
                    """,
                    (now_iso, now_iso, file_hash),
                )
                conn.commit()
        return True

    @staticmethod
    def calculate_file_hash(file_path: Path, chunk_size: int = 8192) -> str:
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(chunk_size):
                sha256.update(chunk)
        return sha256.hexdigest()

    def scan_and_index(self, models_dir: Path) -> dict:
        MODEL_EXTENSIONS = {".safetensors", ".pt", ".ckpt", ".pth", ".sft", ".bin"}
        scanned = 0
        indexed = 0
        errors: list[str] = []

        if not models_dir.exists():
            return {"scanned": 0, "indexed": 0, "errors": ["models directory not found"]}

        for file_path in models_dir.rglob("*"):
            if not file_path.is_file():
                continue
            ext = file_path.suffix.lower()
            if ext not in MODEL_EXTENSIONS:
                continue

            scanned += 1
            model_name = file_path.name

            try:
                file_hash = self.calculate_file_hash(file_path)
                size_bytes = file_path.stat().st_size
                relative_dir = str(file_path.parent.relative_to(models_dir))

                self.upsert(
                    file_hash=file_hash,
                    relative_dir=relative_dir,
                    model_name=model_name,
                    local_path=file_path,
                    size_bytes=size_bytes,
                )
                indexed += 1
            except Exception as e:
                errors.append(f"{model_name}: {str(e)}")
                logger.error(f"Failed to index model {model_name}: {e}")

        return {"scanned": scanned, "indexed": indexed, "errors": errors}
