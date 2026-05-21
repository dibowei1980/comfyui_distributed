"""fix model_operation_logs id autoincrement

Revision ID: 202604120001
Revises: 202604110002
Create Date: 2026-04-12

"""
from alembic import op
import sqlalchemy as sa


revision = "202604120001"
down_revision = "202604110002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
            """
            CREATE TABLE model_operation_logs_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_name VARCHAR(255) NOT NULL,
                operation VARCHAR(32) NOT NULL,
                operation_detail TEXT,
                operator_id VARCHAR(64),
                operator_ip VARCHAR(64),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
            )
            """
        )
        op.execute(
            """
            INSERT INTO model_operation_logs_new (id, model_name, operation, operation_detail, operator_id, operator_ip, created_at)
            SELECT id, model_name, operation, operation_detail, operator_id, operator_ip, created_at FROM model_operation_logs
            """
        )
        op.execute("DROP TABLE model_operation_logs")
        op.execute("ALTER TABLE model_operation_logs_new RENAME TO model_operation_logs")
        op.execute("CREATE INDEX idx_model_op_logs_model ON model_operation_logs (model_name)")
        op.execute("CREATE INDEX idx_model_op_logs_operation ON model_operation_logs (operation)")
        op.execute("CREATE INDEX idx_model_op_logs_created_at ON model_operation_logs (created_at)")
    else:
        op.alter_column(
            "model_operation_logs",
            "id",
            existing_type=sa.BigInteger(),
            type_=sa.Integer(),
            autoincrement=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        op.execute(
            """
            CREATE TABLE model_operation_logs_new (
                id BIGINT PRIMARY KEY,
                model_name VARCHAR(255) NOT NULL,
                operation VARCHAR(32) NOT NULL,
                operation_detail TEXT,
                operator_id VARCHAR(64),
                operator_ip VARCHAR(64),
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
            )
            """
        )
        op.execute(
            """
            INSERT INTO model_operation_logs_new (id, model_name, operation, operation_detail, operator_id, operator_ip, created_at)
            SELECT id, model_name, operation, operation_detail, operator_id, operator_ip, created_at FROM model_operation_logs
            """
        )
        op.execute("DROP TABLE model_operation_logs")
        op.execute("ALTER TABLE model_operation_logs_new RENAME TO model_operation_logs")
        op.execute("CREATE INDEX idx_model_op_logs_model ON model_operation_logs (model_name)")
        op.execute("CREATE INDEX idx_model_op_logs_operation ON model_operation_logs (operation)")
        op.execute("CREATE INDEX idx_model_op_logs_created_at ON model_operation_logs (created_at)")
    else:
        op.alter_column(
            "model_operation_logs",
            "id",
            existing_type=sa.Integer(),
            type_=sa.BigInteger(),
            autoincrement=False,
        )
