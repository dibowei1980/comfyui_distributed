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
            conn.execute(text("ALTER TABLE webapp_workflows ADD COLUMN run_mode VARCHAR(16) NOT NULL DEFAULT '8g'"))
            conn.commit()
            print("Added run_mode column to webapp_workflows")
        except Exception as e:
            if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                print("run_mode column already exists, skipping")
            else:
                print(f"Error adding run_mode: {e}")

        if dialect == 'sqlite':
            try:
                conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS webapp_editable_fields_new (
                        id INTEGER PRIMARY KEY,
                        webapp_id VARCHAR(64) NOT NULL,
                        nodeId VARCHAR(64),
                        nodeName VARCHAR(128),
                        fieldName VARCHAR(128) NOT NULL,
                        fieldType VARCHAR(32) NOT NULL,
                        fieldValue TEXT,
                        displayName VARCHAR(128),
                        description VARCHAR(500),
                        fieldData JSON,
                        required INTEGER NOT NULL DEFAULT 1,
                        editable INTEGER NOT NULL DEFAULT 1,
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT fk_webapp_editable_fields_webapp_id FOREIGN KEY (webapp_id) REFERENCES webapp_workflows(webapp_id) ON DELETE CASCADE,
                        CONSTRAINT uq_webapp_editable_key UNIQUE (webapp_id, nodeId, fieldName)
                    )
                """))
                conn.commit()
                print("Created webapp_editable_fields_new table")

                conn.execute(text("""
                    INSERT INTO webapp_editable_fields_new (
                        id, webapp_id, nodeId, nodeName, fieldName, fieldType, fieldValue,
                        displayName, description, fieldData, required, editable, created_at, updated_at
                    )
                    SELECT 
                        id, webapp_id, nodeId, nodeName, fieldName, fieldType, fieldValue,
                        NULL as displayName, description, NULL as fieldData, 
                        COALESCE(is_editable, 1) as required, COALESCE(is_editable, 1) as editable,
                        created_at, updated_at
                    FROM webapp_editable_fields
                """))
                conn.commit()
                print("Copied data to new table")

                conn.execute(text("DROP TABLE webapp_editable_fields"))
                conn.commit()
                print("Dropped old table")

                conn.execute(text("ALTER TABLE webapp_editable_fields_new RENAME TO webapp_editable_fields"))
                conn.commit()
                print("Renamed new table to webapp_editable_fields")
            except Exception as e:
                print(f"Error migrating webapp_editable_fields: {e}")
        else:
            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields ADD COLUMN displayName VARCHAR(128)"))
                conn.commit()
                print("Added displayName column")
            except Exception as e:
                if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                    print("displayName column already exists, skipping")
                else:
                    print(f"Error adding displayName: {e}")

            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields ADD COLUMN fieldData JSON"))
                conn.commit()
                print("Added fieldData column")
            except Exception as e:
                if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                    print("fieldData column already exists, skipping")
                else:
                    print(f"Error adding fieldData: {e}")

            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields ADD COLUMN required BOOLEAN NOT NULL DEFAULT TRUE"))
                conn.commit()
                print("Added required column")
            except Exception as e:
                if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                    print("required column already exists, skipping")
                else:
                    print(f"Error adding required: {e}")

            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields ADD COLUMN editable BOOLEAN NOT NULL DEFAULT TRUE"))
                conn.commit()
                print("Added editable column")
            except Exception as e:
                if "duplicate column" in str(e).lower() or "already exists" in str(e).lower():
                    print("editable column already exists, skipping")
                else:
                    print(f"Error adding editable: {e}")

            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields ALTER COLUMN fieldValue TYPE TEXT"))
                conn.commit()
                print("Changed fieldValue to TEXT type")
            except Exception as e:
                print(f"Note: Could not change fieldValue type (may need manual intervention): {e}")

            try:
                conn.execute(text("ALTER TABLE webapp_editable_fields DROP COLUMN IF EXISTS widget_container"))
                conn.execute(text("ALTER TABLE webapp_editable_fields DROP COLUMN IF EXISTS default_value"))
                conn.execute(text("ALTER TABLE webapp_editable_fields DROP COLUMN IF EXISTS enum_options"))
                conn.execute(text("ALTER TABLE webapp_editable_fields DROP COLUMN IF EXISTS is_editable"))
                conn.commit()
                print("Dropped old columns")
            except Exception as e:
                print(f"Note: Could not drop old columns: {e}")

        print("Migration completed successfully!")


if __name__ == "__main__":
    run_migration()
