"""update webapp models for worker compatibility

Revision ID: 202604020002
Revises: 202604020001
Create Date: 2026-04-02

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.sqlite import JSON


revision = '202604020002'
down_revision = '202604020001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    op.add_column('webapp_workflows', sa.Column('run_mode', sa.String(16), nullable=False, server_default='8g'))

    if dialect == 'sqlite':
        op.execute('''
            CREATE TABLE IF NOT EXISTS webapp_editable_fields_new (
                id INTEGER PRIMARY KEY,
                webapp_id VARCHAR(64) NOT NULL,
                nodeId VARCHAR(64),
                nodeName VARCHAR(128),
                fieldName VARCHAR(128) NOT NULL,
                fieldType VARCHAR(32) NOT NULL,
                fieldValue TEXT,
                displayName VARCHAR(128),
                description VARCHAR(500),
                fieldData JSON,
                required BOOLEAN NOT NULL DEFAULT 1,
                editable BOOLEAN NOT NULL DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT fk_webapp_editable_fields_webapp_id FOREIGN KEY (webapp_id) REFERENCES webapp_workflows(webapp_id) ON DELETE CASCADE,
                CONSTRAINT uq_webapp_editable_key UNIQUE (webapp_id, nodeId, fieldName)
            )
        ''')

        op.execute('''
            INSERT INTO webapp_editable_fields_new (
                id, webapp_id, nodeId, nodeName, fieldName, fieldType, fieldValue,
                displayName, description, fieldData, required, editable, created_at, updated_at
            )
            SELECT 
                id, webapp_id, nodeId, nodeName, fieldName, fieldType, fieldValue,
                NULL as displayName, description, NULL as fieldData, 
                COALESCE(is_editable, 1) as required, COALESCE(is_editable, 1) as editable,
                created_at, updated_at
            FROM webapp_editable_fields
        ''')

        op.execute('DROP TABLE webapp_editable_fields')
        op.execute('ALTER TABLE webapp_editable_fields_new RENAME TO webapp_editable_fields')
    else:
        try:
            op.add_column('webapp_editable_fields', sa.Column('displayName', sa.String(128), nullable=True))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('fieldData', sa.JSON, nullable=True))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('required', sa.Boolean, nullable=False, server_default='1'))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('editable', sa.Boolean, nullable=False, server_default='1'))
        except Exception:
            pass

        try:
            op.drop_column('webapp_editable_fields', 'widget_container')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'default_value')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'enum_options')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'is_editable')
        except Exception:
            pass

        try:
            op.alter_column('webapp_editable_fields', 'fieldValue', type_=sa.Text, existing_type=sa.String(500))
        except Exception:
            pass


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    op.drop_column('webapp_workflows', 'run_mode')

    if dialect == 'sqlite':
        op.execute('''
            CREATE TABLE IF NOT EXISTS webapp_editable_fields_old (
                id INTEGER PRIMARY KEY,
                webapp_id VARCHAR(64) NOT NULL,
                nodeId VARCHAR(64),
                nodeName VARCHAR(128),
                fieldName VARCHAR(128) NOT NULL,
                fieldType VARCHAR(32) NOT NULL,
                fieldValue VARCHAR(500),
                widget_container JSON NOT NULL DEFAULT '{}',
                default_value JSON,
                enum_options JSON,
                description VARCHAR(500),
                is_editable BOOLEAN NOT NULL DEFAULT 1,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT fk_webapp_editable_fields_webapp_id FOREIGN KEY (webapp_id) REFERENCES webapp_workflows(webapp_id) ON DELETE CASCADE,
                CONSTRAINT uq_webapp_editable_key UNIQUE (webapp_id, nodeId, fieldName)
            )
        ''')

        op.execute('''
            INSERT INTO webapp_editable_fields_old (
                id, webapp_id, nodeId, nodeName, fieldName, fieldType, fieldValue,
                widget_container, default_value, enum_options, description, is_editable, created_at, updated_at
            )
            SELECT 
                id, webapp_id, nodeId, nodeName, fieldName, fieldType, 
                SUBSTR(fieldValue, 1, 500) as fieldValue,
                '{}' as widget_container, NULL as default_value, NULL as enum_options,
                description, editable as is_editable, created_at, updated_at
            FROM webapp_editable_fields
        ''')

        op.execute('DROP TABLE webapp_editable_fields')
        op.execute('ALTER TABLE webapp_editable_fields_old RENAME TO webapp_editable_fields')
    else:
        try:
            op.add_column('webapp_editable_fields', sa.Column('widget_container', sa.JSON, nullable=False, server_default='{}'))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('default_value', sa.JSON, nullable=True))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('enum_options', sa.JSON, nullable=True))
        except Exception:
            pass
        try:
            op.add_column('webapp_editable_fields', sa.Column('is_editable', sa.Boolean, nullable=False, server_default='1'))
        except Exception:
            pass

        try:
            op.drop_column('webapp_editable_fields', 'displayName')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'fieldData')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'required')
        except Exception:
            pass
        try:
            op.drop_column('webapp_editable_fields', 'editable')
        except Exception:
            pass
