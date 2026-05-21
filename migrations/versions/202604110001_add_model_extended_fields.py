"""add model extended fields

Revision ID: 202604110001
Revises: 202604100001
Create Date: 2026-04-11

"""
from alembic import op
import sqlalchemy as sa


revision = "202604110001"
down_revision = "202604100001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("model_hashes", sa.Column("cover_image", sa.String(512), nullable=True))
    op.add_column("model_hashes", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("model_hashes", sa.Column("tags", sa.JSON(), nullable=True))
    op.add_column("model_hashes", sa.Column("created_by", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("model_hashes", "created_by")
    op.drop_column("model_hashes", "tags")
    op.drop_column("model_hashes", "description")
    op.drop_column("model_hashes", "cover_image")
