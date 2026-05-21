"""add token_plain column to api_tokens

Revision ID: 202604210002
Revises: 202604210001
Create Date: 2026-05-21
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "202604210002"
down_revision = "202604210001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("api_tokens")}
    if "token_plain" in columns:
        return
    op.add_column(
        "api_tokens",
        sa.Column("token_plain", sa.String(length=128), nullable=True),
    )
    op.execute(
        "UPDATE api_tokens SET token_plain = token_prefix WHERE token_plain IS NULL"
    )
    op.alter_column("api_tokens", "token_plain", nullable=False)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("api_tokens")}
    if "token_plain" in columns:
        op.drop_column("api_tokens", "token_plain")
