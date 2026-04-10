"""add remote_task_id to tasks

Revision ID: 202604090001
Revises: 202604080001
Create Date: 2026-04-09

"""
import sqlalchemy as sa
from alembic import op

revision = "202604090001"
down_revision = "202604080001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    try:
        op.add_column(
            "tasks",
            sa.Column("remote_task_id", sa.String(128), nullable=True),
        )
    except Exception:
        pass


def downgrade() -> None:
    try:
        op.drop_column("tasks", "remote_task_id")
    except Exception:
        pass
