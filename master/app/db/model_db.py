from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from shared.config import get_settings

_settings = get_settings()
_model_db_dsn = _settings.storage.MODEL_DB_DSN

if _model_db_dsn.startswith("sqlite:///") and not _model_db_dsn.endswith(":memory:"):
    db_path = Path(_model_db_dsn.removeprefix("sqlite:///"))
    db_path.parent.mkdir(parents=True, exist_ok=True)

model_engine = create_engine(
    _model_db_dsn,
    pool_size=1,
    max_overflow=0,
    pool_recycle=1800,
    future=True,
)

ModelSessionLocal = sessionmaker(bind=model_engine, autoflush=False, autocommit=False, class_=Session)


def get_model_db() -> Generator[Session, None, None]:
    db = ModelSessionLocal()
    try:
        yield db
    finally:
        db.close()


def check_model_db_ready() -> bool:
    with model_engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return True


def get_model_db_revision() -> str | None:
    try:
        with model_engine.connect() as conn:
            revision = conn.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar_one_or_none()
            return revision
    except SQLAlchemyError:
        return None


def init_model_db() -> None:
    from master.app.models.entities import ModelHash, ModelPath, ModelOperationLog
    from sqlalchemy import MetaData
    
    model_metadata = MetaData()
    for table in [ModelHash.__table__, ModelPath.__table__, ModelOperationLog.__table__]:
        table.tometadata(model_metadata)
    
    model_metadata.create_all(bind=model_engine)
