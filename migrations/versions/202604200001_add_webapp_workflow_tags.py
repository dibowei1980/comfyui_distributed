"""add tags column to webapp_workflows

Revision ID: 202604200001
Revises: 202604180001
Create Date: 2026-04-20
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect


revision = "202604200001"
down_revision = "202604180001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("webapp_workflows")}
    if "tags" not in columns:
        op.add_column("webapp_workflows", sa.Column("tags", sa.JSON(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {col["name"] for col in inspector.get_columns("webapp_workflows")}
    if "tags" in columns:
        op.drop_column("webapp_workflows", "tags")
