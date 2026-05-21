"""add model operation logs table

Revision ID: 202604110002
Revises: 202604110001
Create Date: 2026-04-11

"""
from alembic import op
import sqlalchemy as sa


revision = "202604110002"
down_revision = "202604110001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_operation_logs",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("model_name", sa.String(255), nullable=False),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("operation_detail", sa.Text(), nullable=True),
        sa.Column("operator_id", sa.String(64), nullable=True),
        sa.Column("operator_ip", sa.String(64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("idx_model_op_logs_model", "model_operation_logs", ["model_name"])
    op.create_index("idx_model_op_logs_operation", "model_operation_logs", ["operation"])
    op.create_index("idx_model_op_logs_created_at", "model_operation_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("idx_model_op_logs_created_at", "model_operation_logs")
    op.drop_index("idx_model_op_logs_operation", "model_operation_logs")
    op.drop_index("idx_model_op_logs_model", "model_operation_logs")
    op.drop_table("model_operation_logs")
