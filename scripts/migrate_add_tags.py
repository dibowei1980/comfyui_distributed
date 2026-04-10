import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text
from shared.config import get_settings


def run_migration():
    settings = get_settings()
    db_dsn = settings.db.DB_DSN
    engine = create_engine(db_dsn)

    with engine.connect() as conn:
        dialect = engine.dialect.name

        print(f"Running migration on {dialect}...")

        try:
            conn.execute(text("ALTER TABLE webapp_workflows ADD COLUMN tags JSON"))
            conn.commit()
            print("Added tags column to webapp_workflows")
        except Exception as e:
            if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                print("tags column already exists, skipping")
            else:
                print(f"Error adding tags: {e}")

        print("Migration completed successfully!")


if __name__ == "__main__":
    run_migration()
