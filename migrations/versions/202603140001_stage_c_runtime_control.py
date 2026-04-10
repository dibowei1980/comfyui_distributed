import sqlalchemy as sa
from alembic import op

revision = "202603140001"
down_revision = "202603130001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workers",
        sa.Column("consecutive_timeout_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column("tasks", sa.Column("timeout_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tasks", sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "tasks",
        sa.Column("schedule_attempt", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("tasks", "schedule_attempt")
    op.drop_column("tasks", "last_progress_at")
    op.drop_column("tasks", "timeout_at")
    op.drop_column("workers", "consecutive_timeout_count")
