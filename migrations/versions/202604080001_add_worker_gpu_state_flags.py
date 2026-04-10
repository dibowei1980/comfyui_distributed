"""add worker gpu state flags

Revision ID: 202604080001
Revises: 202604070002
Create Date: 2026-04-08

"""
import sqlalchemy as sa
from alembic import op

revision = "202604080001"
down_revision = "202604070002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    try:
        op.add_column(
            "worker_gpus",
            sa.Column("is_normal", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    except Exception:
        pass
    try:
        op.add_column(
            "worker_gpus",
            sa.Column("is_overloaded", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    except Exception:
        pass


def downgrade() -> None:
    try:
        op.drop_column("worker_gpus", "is_overloaded")
    except Exception:
        pass
    try:
        op.drop_column("worker_gpus", "is_normal")
    except Exception:
        pass
