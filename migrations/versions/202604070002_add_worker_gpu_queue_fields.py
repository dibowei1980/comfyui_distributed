"""add worker gpu queue fields

Revision ID: 202604070002
Revises: 202604070001
Create Date: 2026-04-07

"""
import sqlalchemy as sa
from alembic import op

revision = "202604070002"
down_revision = "202604070001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    try:
        op.add_column(
            "worker_gpus",
            sa.Column("comfyui_running", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    except Exception:
        pass
    try:
        op.add_column(
            "worker_gpus",
            sa.Column("comfy_queue_task_count", sa.Integer(), nullable=False, server_default="0"),
        )
    except Exception:
        pass


def downgrade() -> None:
    try:
        op.drop_column("worker_gpus", "comfy_queue_task_count")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "comfyui_running")
    except Exception:
        pass
