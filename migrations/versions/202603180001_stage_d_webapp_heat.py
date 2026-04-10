import sqlalchemy as sa
from alembic import op

revision = "202603180001"
down_revision = "202603140001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("last_webapp_id", sa.String(length=128), nullable=True))
    op.add_column("tasks", sa.Column("webapp_id", sa.String(length=128), nullable=True))
    op.add_column("tasks", sa.Column("webapp_node_info", sa.JSON(), nullable=True))
    op.create_index("idx_tasks_webapp_id", "tasks", ["webapp_id"], unique=False)
    op.create_index("idx_tasks_status_priority_created", "tasks", ["status", "priority", "created_at"], unique=False)
    op.create_index(
        "idx_workers_status_capacity",
        "workers",
        ["status", "current_task_count", "max_concurrency", "id"],
        unique=False,
    )

    op.create_table(
        "worker_webapp_heat",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("worker_id", sa.BigInteger(), nullable=False),
        sa.Column("webapp_id", sa.String(length=128), nullable=False),
        sa.Column("heat_score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("consecutive_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["worker_id"], ["workers.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("worker_id", "webapp_id", name="uq_worker_webapp_heat"),
    )
    op.create_index(
        "idx_worker_webapp_heat_schedule",
        "worker_webapp_heat",
        ["webapp_id", "heat_score", "worker_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_worker_webapp_heat_schedule", table_name="worker_webapp_heat")
    op.drop_table("worker_webapp_heat")
    op.drop_index("idx_workers_status_capacity", table_name="workers")
    op.drop_index("idx_tasks_status_priority_created", table_name="tasks")
    op.drop_index("idx_tasks_webapp_id", table_name="tasks")
    op.drop_column("tasks", "webapp_node_info")
    op.drop_column("tasks", "webapp_id")
    op.drop_column("workers", "last_webapp_id")
