"""change cover_image to text for base64

Revision ID: 202604130001
Revises: 202604120001
Create Date: 2026-04-13

"""
from alembic import op
import sqlalchemy as sa


revision = "202604130001"
down_revision = "202604120001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.alter_column(
            "cover_image",
            existing_type=sa.String(512),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.alter_column(
            "cover_image",
            existing_type=sa.Text(),
            type_=sa.String(512),
            existing_nullable=True,
        )
