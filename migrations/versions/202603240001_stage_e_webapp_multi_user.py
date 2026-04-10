import sqlalchemy as sa
from alembic import op

revision = "202603240001"
down_revision = "202603180001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("webapp_workflows", sa.Column("owner_user_id", sa.String(length=64), nullable=True))
    op.add_column("webapp_workflows", sa.Column("owner_username", sa.String(length=128), nullable=True))
    op.execute("UPDATE webapp_workflows SET owner_user_id = COALESCE(created_by, 'guest') WHERE owner_user_id IS NULL")
    op.alter_column("webapp_workflows", "owner_user_id", nullable=False)
    op.create_index("ix_webapp_workflows_owner_user_id", "webapp_workflows", ["owner_user_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_webapp_workflows_owner_user_id", table_name="webapp_workflows")
    op.drop_column("webapp_workflows", "owner_username")
    op.drop_column("webapp_workflows", "owner_user_id")
