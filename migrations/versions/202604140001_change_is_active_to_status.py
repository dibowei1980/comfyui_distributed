"""change is_active to status enum

Revision ID: 202604140001
Revises: 202604130001
Create Date: 2026-04-14

"""
from alembic import op
import sqlalchemy as sa


revision = "202604140001"
down_revision = "202604130001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.add_column(sa.Column("status", sa.String(32), nullable=True))
    
    op.execute(
        "UPDATE model_hashes SET status = CASE WHEN is_active = TRUE THEN 'active' ELSE 'inactive' END"
    )
    
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.alter_column("status", nullable=False)
        batch_op.drop_column("is_active")


def downgrade() -> None:
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.add_column(sa.Column("is_active", sa.Boolean, nullable=True))
    
    op.execute(
        "UPDATE model_hashes SET is_active = CASE WHEN status = 'active' THEN TRUE ELSE FALSE END"
    )
    
    with op.batch_alter_table("model_hashes") as batch_op:
        batch_op.alter_column("is_active", nullable=False)
        batch_op.drop_column("status")
