import sqlalchemy as sa
from alembic import op

revision = "202603110001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workers",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("hostname", sa.String(length=128), nullable=False),
        sa.Column("ip", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("auth_token_hash", sa.String(length=255), nullable=True),
        sa.Column("last_heartbeat", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_task_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_concurrency", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        "worker_gpus",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("worker_id", sa.BigInteger(), sa.ForeignKey("workers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("gpu_index", sa.Integer(), nullable=False),
        sa.Column("gpu_name", sa.String(length=128), nullable=False),
        sa.Column("total_memory_mb", sa.Integer(), nullable=False),
        sa.Column("used_memory_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("utilization_percent", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("temperature_c", sa.Integer(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("worker_id", "gpu_index", name="uq_worker_gpu"),
    )
    op.create_table(
        "tasks",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("client_request_id", sa.String(length=128), nullable=True),
        sa.Column("workflow_json", sa.JSON(), nullable=False),
        sa.Column("input_files", sa.JSON(), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("assigned_worker_id", sa.BigInteger(), sa.ForeignKey("workers.id"), nullable=True),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_retries", sa.Integer(), nullable=False, server_default="2"),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("required_vram_mb", sa.Integer(), nullable=True),
        sa.Column("estimated_vram_mb", sa.Integer(), nullable=True),
        sa.Column("vram_estimate_source", sa.String(length=32), nullable=True),
        sa.Column("required_models", sa.JSON(), nullable=True),
        sa.Column("workflow_signature", sa.String(length=128), nullable=True),
        sa.Column("resource_spec_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("client_request_id", name="uq_tasks_client_request_id"),
    )
    op.create_index("ix_tasks_status_priority_created", "tasks", ["status", "priority", "created_at"])
    op.create_index("ix_tasks_assigned_status", "tasks", ["assigned_worker_id", "status"])
    op.create_index("ix_workers_status_heartbeat", "workers", ["status", "last_heartbeat"])
    op.create_index("ix_worker_gpus_worker_updated", "worker_gpus", ["worker_id", "updated_at"])
    op.create_table(
        "tasks_archive",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("client_request_id", sa.String(length=128), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("archive_reason", sa.String(length=32), nullable=False, server_default="retention_expired"),
    )
    op.create_index("ix_tasks_archive_completed_status", "tasks_archive", ["completed_at", "status"])
    op.create_index("ix_tasks_archive_created_at", "tasks_archive", ["archived_at"])
    op.create_index("ix_tasks_archive_client_request", "tasks_archive", ["client_request_id"])
    op.create_table(
        "worker_model_cache",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("worker_id", sa.BigInteger(), nullable=False),
        sa.Column("model_key", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("ref_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("last_access_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("source", sa.String(length=32), nullable=True),
        sa.UniqueConstraint("worker_id", "model_key", name="uq_worker_model_key"),
    )
    op.create_index("ix_worker_model_key_status", "worker_model_cache", ["model_key", "status", "updated_at"])
    op.create_table(
        "webapp_workflows",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("webapp_id", sa.String(length=64), nullable=False),
        sa.Column("workflow_json", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("webapp_id", name="uq_webapp_workflows_webapp_id"),
    )
    op.create_table(
        "webapp_editable_fields",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "webapp_id",
            sa.String(length=64),
            sa.ForeignKey("webapp_workflows.webapp_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("nodeId", sa.String(length=64), nullable=True),
        sa.Column("nodeName", sa.String(length=128), nullable=True),
        sa.Column("fieldName", sa.String(length=128), nullable=False),
        sa.Column("fieldType", sa.String(length=32), nullable=False),
        sa.Column("fieldValue", sa.String(length=500), nullable=True),
        sa.Column("widget_container", sa.JSON(), nullable=False),
        sa.Column("default_value", sa.JSON(), nullable=True),
        sa.Column("enum_options", sa.JSON(), nullable=True),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("is_editable", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("webapp_id", "nodeId", "fieldName", name="uq_webapp_editable_key"),
    )
    op.create_index("ix_webapp_workflows_updated", "webapp_workflows", ["updated_at"])
    op.create_index("ix_webapp_editable_fields_type_updated", "webapp_editable_fields", ["fieldType", "updated_at"])
    op.create_index("ix_webapp_editable_fields_editable", "webapp_editable_fields", ["webapp_id", "is_editable"])


def downgrade() -> None:
    op.drop_index("ix_webapp_editable_fields_editable", table_name="webapp_editable_fields")
    op.drop_index("ix_webapp_editable_fields_type_updated", table_name="webapp_editable_fields")
    op.drop_index("ix_webapp_workflows_updated", table_name="webapp_workflows")
    op.drop_table("webapp_editable_fields")
    op.drop_table("webapp_workflows")
    op.drop_index("ix_worker_model_key_status", table_name="worker_model_cache")
    op.drop_table("worker_model_cache")
    op.drop_index("ix_tasks_archive_client_request", table_name="tasks_archive")
    op.drop_index("ix_tasks_archive_created_at", table_name="tasks_archive")
    op.drop_index("ix_tasks_archive_completed_status", table_name="tasks_archive")
    op.drop_table("tasks_archive")
    op.drop_index("ix_worker_gpus_worker_updated", table_name="worker_gpus")
    op.drop_index("ix_workers_status_heartbeat", table_name="workers")
    op.drop_index("ix_tasks_assigned_status", table_name="tasks")
    op.drop_index("ix_tasks_status_priority_created", table_name="tasks")
    op.drop_table("tasks")
    op.drop_table("worker_gpus")
    op.drop_table("workers")
