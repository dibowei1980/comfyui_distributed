import sqlalchemy as sa
from alembic import op

revision = "202603310001"
down_revision = "202603240001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("webapp_workflows", sa.Column("is_published", sa.Boolean(), nullable=True))
    op.add_column("webapp_workflows", sa.Column("published_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("webapp_workflows", sa.Column("published_by_user_id", sa.String(length=64), nullable=True))
    op.add_column("webapp_workflows", sa.Column("published_by_username", sa.String(length=128), nullable=True))
    op.execute("UPDATE webapp_workflows SET is_published = FALSE WHERE is_published IS NULL")
    op.alter_column("webapp_workflows", "is_published", nullable=False)
    op.create_index("ix_webapp_workflows_is_published", "webapp_workflows", ["is_published"], unique=False)
    op.create_index(
        "ix_webapp_workflows_published_by_user_id",
        "webapp_workflows",
        ["published_by_user_id"],
        unique=False,
    )

    op.add_column("tasks", sa.Column("submitted_by_user_id", sa.String(length=64), nullable=True))
    op.add_column("tasks", sa.Column("submitted_by_username", sa.String(length=128), nullable=True))
    op.add_column("tasks", sa.Column("submitted_by_permissions", sa.JSON(), nullable=True))
    op.create_index("ix_tasks_submitted_by_user_id", "tasks", ["submitted_by_user_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_tasks_submitted_by_user_id", table_name="tasks")
    op.drop_column("tasks", "submitted_by_permissions")
    op.drop_column("tasks", "submitted_by_username")
    op.drop_column("tasks", "submitted_by_user_id")

    op.drop_index("ix_webapp_workflows_published_by_user_id", table_name="webapp_workflows")
    op.drop_index("ix_webapp_workflows_is_published", table_name="webapp_workflows")
    op.drop_column("webapp_workflows", "published_by_username")
    op.drop_column("webapp_workflows", "published_by_user_id")
    op.drop_column("webapp_workflows", "published_at")
    op.drop_column("webapp_workflows", "is_published")
