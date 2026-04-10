import sqlalchemy as sa
from alembic import op

revision = "202603130001"
down_revision = "202603110001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workers", sa.Column("worker_id", sa.String(length=128), nullable=True))
    op.execute("UPDATE workers SET worker_id = id::text WHERE worker_id IS NULL")
    op.alter_column("workers", "worker_id", nullable=False)
    op.create_unique_constraint("uq_workers_worker_id", "workers", ["worker_id"])
    op.add_column("tasks", sa.Column("outputs", sa.JSON(), nullable=True))
    op.add_column("tasks", sa.Column("node_errors", sa.JSON(), nullable=True))
    op.add_column("tasks", sa.Column("progress", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("tasks", "progress")
    op.drop_column("tasks", "node_errors")
    op.drop_column("tasks", "outputs")
    op.drop_constraint("uq_workers_worker_id", "workers", type_="unique")
    op.drop_column("workers", "worker_id")
