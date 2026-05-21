"""add performance indexes

Revision ID: 202604180001
Revises: 202604170002
Create Date: 2026-04-18

"""
from alembic import op


revision = "202604180001"
down_revision = "202604170002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    op.create_index("ix_tasks_status", "tasks", ["status"], unique=False)
    op.create_index("ix_tasks_assigned_worker_id", "tasks", ["assigned_worker_id"], unique=False)
    op.create_index("ix_tasks_created_at", "tasks", ["created_at"], unique=False)
    op.create_index("ix_tasks_webapp_id", "tasks", ["webapp_id"], unique=False)
    op.create_index("ix_worker_model_cache_worker_id", "worker_model_cache", ["worker_id"], unique=False)
    op.create_index("ix_scheduling_logs_created_at", "scheduling_logs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_scheduling_logs_created_at", table_name="scheduling_logs")
    op.drop_index("ix_worker_model_cache_worker_id", table_name="worker_model_cache")
    op.drop_index("ix_tasks_webapp_id", table_name="tasks")
    op.drop_index("ix_tasks_created_at", table_name="tasks")
    op.drop_index("ix_tasks_assigned_worker_id", table_name="tasks")
    op.drop_index("ix_tasks_status", table_name="tasks")
