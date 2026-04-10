"""add name and description to webapp_workflows

Revision ID: 202604020001
Revises: 202603310001_stage_g_sso_rbac
Create Date: 2026-04-02

"""
from alembic import op
import sqlalchemy as sa


revision = '202604020001'
down_revision = '202603310001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('webapp_workflows', sa.Column('name', sa.String(128), nullable=True))
    op.add_column('webapp_workflows', sa.Column('description', sa.String(500), nullable=True))


def downgrade() -> None:
    op.drop_column('webapp_workflows', 'description')
    op.drop_column('webapp_workflows', 'name')
