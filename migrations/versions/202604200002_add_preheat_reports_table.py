"""add preheat_reports table

Revision ID: 202604200002
Revises: 202604200001
Create Date: 2026-04-20
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "202604200002"
down_revision = "202604200001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if "preheat_reports" in tables:
        return
    op.create_table(
        "preheat_reports",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("plan_id", sa.String(length=128), nullable=False),
        sa.Column("success", sa.Boolean(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    if "preheat_reports" in tables:
        op.drop_table("preheat_reports")
