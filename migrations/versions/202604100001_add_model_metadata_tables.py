"""add model metadata tables

Revision ID: 202604100001
Revises: 202604090001
Create Date: 2026-04-10

"""
from alembic import op
import sqlalchemy as sa


revision = "202604100001"
down_revision = "202604090001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "model_type_dirs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("model_type", sa.String(32), nullable=False, unique=True),
        sa.Column("relative_dir", sa.String(255), nullable=False),
        sa.Column("description", sa.String(500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("idx_model_type_dirs_type", "model_type_dirs", ["model_type"])

    op.execute(
        """
        INSERT INTO model_type_dirs (model_type, relative_dir, description) VALUES
        ('checkpoint', 'checkpoints', '主模型/底模'),
        ('lora', 'loras', 'LoRA 微调模型'),
        ('vae', 'vae', 'VAE 编解码器'),
        ('vae_approx', 'vae_approx', 'VAE 近似模型'),
        ('clip', 'clip', 'CLIP 模型'),
        ('clip_vision', 'clip_vision', 'CLIP 视觉编码器'),
        ('text_encoders', 'text_encoders', '文本编码器'),
        ('unet', 'unet', 'UNet 模型'),
        ('diffusion_models', 'diffusion_models', '扩散模型'),
        ('controlnet', 'controlnet', 'ControlNet 模型'),
        ('embeddings', 'embeddings', '文本嵌入'),
        ('upscale', 'upscale_models', '超分辨率模型'),
        ('latent_upscale_models', 'latent_upscale_models', '潜空间超分模型'),
        ('hypernetworks', 'hypernetworks', '超网络'),
        ('photomaker', 'photomaker', 'PhotoMaker 模型'),
        ('style_models', 'style_models', '风格模型'),
        ('gligen', 'gligen', 'GLIGEN 模型'),
        ('diffusers', 'diffusers', 'Diffusers 模型'),
        ('model_patches', 'model_patches', '模型补丁'),
        ('audio_encoders', 'audio_encoders', '音频编码器'),
        ('sam', 'sam', 'SAM 分割模型'),
        ('yolo', 'yolo', 'YOLO 目标检测模型')
        """
    )

    op.create_table(
        "model_paths",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("file_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("source_path", sa.String(1024), nullable=False, unique=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("idx_model_paths_hash", "model_paths", ["file_hash"])

    op.create_table(
        "model_hashes",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("model_name", sa.String(255), nullable=False, unique=True),
        sa.Column(
            "model_type",
            sa.String(32),
            sa.ForeignKey("model_type_dirs.model_type", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "file_hash",
            sa.String(64),
            sa.ForeignKey("model_paths.file_hash", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("relative_dir", sa.String(255), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, default=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("idx_model_hashes_name", "model_hashes", ["model_name"])
    op.create_index("idx_model_hashes_hash", "model_hashes", ["file_hash"])
    op.create_index("idx_model_hashes_type", "model_hashes", ["model_type"])


def downgrade() -> None:
    op.drop_index("idx_model_hashes_type", table_name="model_hashes")
    op.drop_index("idx_model_hashes_hash", table_name="model_hashes")
    op.drop_index("idx_model_hashes_name", table_name="model_hashes")
    op.drop_table("model_hashes")

    op.drop_index("idx_model_paths_hash", table_name="model_paths")
    op.drop_table("model_paths")

    op.drop_index("idx_model_type_dirs_type", table_name="model_type_dirs")
    op.drop_table("model_type_dirs")
