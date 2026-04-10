"""add worker gpu runtime fields

Revision ID: 202604070001
Revises: 202604020002
Create Date: 2026-04-07

"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.sqlite import JSON

revision = "202604070001"
down_revision = "202604020002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    process_type = JSON() if dialect == "sqlite" else sa.JSON()
    try:
        op.add_column("worker_gpus", sa.Column("gpu_core_count", sa.Integer(), nullable=True))
    except Exception:
        pass
    try:
        op.add_column(
            "worker_gpus",
            sa.Column("process_count", sa.Integer(), nullable=False, server_default="0"),
        )
    except Exception:
        pass
    try:
        op.add_column("worker_gpus", sa.Column("active_processes", process_type, nullable=True))
    except Exception:
        pass
    try:
        op.add_column("worker_gpus", sa.Column("normal_since", sa.DateTime(timezone=True), nullable=True))
    except Exception:
        pass
    try:
        op.add_column("worker_gpus", sa.Column("overload_since", sa.DateTime(timezone=True), nullable=True))
    except Exception:
        pass
    try:
        op.create_table(
            "scheduling_logs",
            sa.Column("id", sa.BigInteger(), primary_key=True),
            sa.Column("task_id", sa.BigInteger(), nullable=True),
            sa.Column("worker_id", sa.BigInteger(), nullable=True),
            sa.Column("webapp_id", sa.String(length=128), nullable=True),
            sa.Column("level", sa.String(length=16), nullable=False, server_default="info"),
            sa.Column("event", sa.String(length=64), nullable=False),
            sa.Column("decision_reason", sa.String(length=255), nullable=False),
            sa.Column("detail", process_type, nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
    except Exception:
        pass


def downgrade() -> None:
    try:
        op.drop_table("scheduling_logs")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "normal_since")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "overload_since")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "active_processes")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "process_count")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "gpu_core_count")
    except Exception:
        pass
