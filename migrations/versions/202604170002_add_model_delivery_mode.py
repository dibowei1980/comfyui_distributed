"""add model_delivery_mode to workers

Revision ID: 202604170002
Revises: 202604170001
Create Date: 2026-04-17

"""
from alembic import op
import sqlalchemy as sa


revision = "202604170002"
down_revision = "202604170001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("workers") as batch_op:
        batch_op.add_column(sa.Column("model_delivery_mode", sa.String(32), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("workers") as batch_op:
        batch_op.drop_column("model_delivery_mode")
