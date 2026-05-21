from collections.abc import Generator
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from shared.config import get_settings

settings = get_settings()
engine = create_engine(
    settings.db.DB_DSN,
    pool_size=settings.db.DB_POOL_SIZE,
    max_overflow=settings.db.DB_MAX_OVERFLOW,
    pool_recycle=settings.db.DB_POOL_RECYCLE_SEC,
    future=True,
    connect_args={"timeout": 30} if settings.db.DB_DSN.startswith("sqlite") else {},
)

if engine.url.drivername.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record) -> None:
        del connection_record
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.close()

if engine.url.drivername.startswith("postgresql"):
    @event.listens_for(engine, "connect")
    def _set_postgres_timezone(dbapi_connection, connection_record) -> None:
        del connection_record
        with dbapi_connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE %s", (settings.app.TIMEZONE,))

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_db_ready() -> bool:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return True


def get_current_db_revision() -> str | None:
    try:
        with engine.connect() as conn:
            revision = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar_one_or_none()
            return revision
    except SQLAlchemyError:
        return None


def get_expected_head_revision() -> str:
    root_dir = Path(__file__).resolve().parents[3]
    alembic_ini = root_dir / "migrations" / "alembic.ini"
    alembic_cfg = Config(str(alembic_ini))
    alembic_cfg.set_main_option("sqlalchemy.url", settings.db.DB_DSN)
    script = ScriptDirectory.from_config(alembic_cfg)
    return script.get_current_head()


def check_migration_ready() -> bool:
    current = get_current_db_revision()
    expected = get_expected_head_revision()
    return current == expected


def archive_expired_tasks_once(retention_days: int, batch_size: int) -> int:
    if engine.url.drivername.startswith("sqlite"):
        return 0
    sql = text(
        """
        WITH candidates AS (
            SELECT id, status, client_request_id, completed_at, to_jsonb(tasks) AS payload
            FROM tasks
            WHERE status IN ('completed', 'failed', 'cancelled')
              AND completed_at IS NOT NULL
              AND completed_at < NOW() - make_interval(days => :retention_days)
            ORDER BY completed_at ASC
            LIMIT :batch_size
            FOR UPDATE SKIP LOCKED
        ),
        inserted AS (
            INSERT INTO tasks_archive (task_id, status, client_request_id, payload, completed_at, archive_reason)
            SELECT id, status, client_request_id, payload, completed_at, 'retention_expired'
            FROM candidates
            RETURNING task_id
        )
        DELETE FROM tasks
        WHERE id IN (SELECT task_id FROM inserted)
        """
    )
    with engine.begin() as conn:
        result = conn.execute(sql, {"retention_days": retention_days, "batch_size": batch_size})
    return result.rowcount or 0


def purge_archived_tasks_once(purge_days: int, batch_size: int) -> int:
    if engine.url.drivername.startswith("sqlite"):
        return 0
    sql = text(
        """
        DELETE FROM tasks_archive
        WHERE id IN (
            SELECT id FROM tasks_archive
            WHERE archived_at < NOW() - make_interval(days => :purge_days)
            ORDER BY archived_at ASC
            LIMIT :batch_size
        )
        """
    )
    with engine.begin() as conn:
        result = conn.execute(sql, {"purge_days": purge_days, "batch_size": batch_size})
    return result.rowcount or 0
