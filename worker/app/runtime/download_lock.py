import hashlib
import os
import time
from pathlib import Path
from typing import Protocol


class DownloadLock(Protocol):
    def acquire(self, timeout_sec: float = 300.0) -> bool:
        ...
    
    def release(self) -> None:
        ...
    
    def __enter__(self) -> "DownloadLock":
        ...
    
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        ...


class LocalFileLock:
    def __init__(self, lock_dir: Path, lock_name: str, ttl_sec: int = 1800) -> None:
        self._lock_dir = lock_dir
        self._lock_name = lock_name
        self._ttl_sec = ttl_sec
        self._lock_path = lock_dir / f"{lock_name}.lock"
        self._fd: int | None = None
        self._lock_dir.mkdir(parents=True, exist_ok=True)
    
    def acquire(self, timeout_sec: float = 300.0) -> bool:
        start = time.monotonic()
        while True:
            try:
                self._fd = os.open(
                    str(self._lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o644,
                )
                os.write(self._fd, str(int(time.time())).encode("utf-8"))
                return True
            except FileExistsError:
                try:
                    with open(self._lock_path, "r") as f:
                        content = f.read().strip()
                    created_at = float(content) if content else 0
                    if time.time() - created_at > self._ttl_sec:
                        try:
                            os.unlink(self._lock_path)
                        except FileNotFoundError:
                            pass
                except (FileNotFoundError, ValueError):
                    pass
            
            if time.monotonic() - start >= timeout_sec:
                return False
            time.sleep(0.5)
    
    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            os.unlink(self._lock_path)
        except FileNotFoundError:
            pass
    
    def __enter__(self) -> "LocalFileLock":
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


class DbAdvisoryLock:
    def __init__(self, db_dsn: str, lock_key: str, ttl_sec: int = 1800) -> None:
        self._db_dsn = db_dsn
        self._lock_key = self._compute_lock_key(lock_key)
        self._ttl_sec = ttl_sec
        self._conn = None
    
    @staticmethod
    def _compute_lock_key(lock_name: str) -> int:
        digest = hashlib.sha256(lock_name.encode("utf-8")).digest()[:8]
        key = int.from_bytes(digest, byteorder="big", signed=False)
        return key & 0x7FFFFFFFFFFFFFFF
    
    def acquire(self, timeout_sec: float = 300.0) -> bool:
        if not self._db_dsn.startswith("postgresql"):
            return True
        
        try:
            import psycopg2
        except ImportError:
            return True
        
        start = time.monotonic()
        while True:
            try:
                if self._conn is None:
                    self._conn = psycopg2.connect(self._db_dsn)
                    self._conn.autocommit = True
                
                with self._conn.cursor() as cur:
                    cur.execute("SELECT pg_try_advisory_lock(%s)", (self._lock_key,))
                    result = cur.fetchone()
                    if result and result[0]:
                        return True
            except Exception:
                if self._conn is not None:
                    try:
                        self._conn.close()
                    except Exception:
                        pass
                    self._conn = None
            
            if time.monotonic() - start >= timeout_sec:
                return False
            time.sleep(0.5)
    
    def release(self) -> None:
        if self._conn is None:
            return
        
        if not self._db_dsn.startswith("postgresql"):
            return
        
        try:
            with self._conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (self._lock_key,))
        except Exception:
            pass
        finally:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
    
    def __enter__(self) -> "DbAdvisoryLock":
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()


class NopLock:
    def acquire(self, timeout_sec: float = 300.0) -> bool:
        return True
    
    def release(self) -> None:
        pass
    
    def __enter__(self) -> "NopLock":
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        pass


def create_download_lock(
    model_key: str,
    model_delivery_mode: str,
    cache_root: Path,
    db_dsn: str,
    ttl_sec: int = 1800,
) -> DownloadLock:
    safe_key = model_key.replace("/", "_").replace("\\", "_").replace(":", "_")
    
    if model_delivery_mode == "shared":
        lock_dir = cache_root / ".locks"
        return LocalFileLock(lock_dir=lock_dir, lock_name=safe_key, ttl_sec=ttl_sec)
    elif model_delivery_mode == "local":
        if db_dsn.startswith("postgresql"):
            return DbAdvisoryLock(db_dsn=db_dsn, lock_key=model_key, ttl_sec=ttl_sec)
        else:
            lock_dir = cache_root / ".locks"
            return LocalFileLock(lock_dir=lock_dir, lock_name=safe_key, ttl_sec=ttl_sec)
    else:
        return NopLock()
