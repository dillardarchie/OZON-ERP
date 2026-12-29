"""Add durable collect-box category sync jobs and cache trust/version columns.

Revision ID: 0046_catalog_category_sync
Revises: 0045_catalog_rich_templates
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0046_catalog_category_sync"
down_revision = "0045_catalog_rich_templates"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    # 历史 category_mappings（101 行）标记为 legacy/untrusted，不删除生产数据；
    # 新代码读取时会忽略旧版本/不可信缓存并在业务校验通过后才写入 v2。
    with op.batch_alter_table("category_mappings") as batch_op:
        batch_op.add_column(
            sa.Column("cache_version", sa.String(16), nullable=False, server_default="legacy")
        )
        batch_op.add_column(
            sa.Column("trusted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(
            sa.Column("source_platform", sa.String(32), nullable=False, server_default="")
        )
        batch_op.add_column(
            sa.Column("layer", sa.String(32), nullable=False, server_default="")
        )

    op.create_table(
        "catalog_category_sync_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("trigger", sa.String(24), nullable=False, server_default="collect_page"),
        sa.Column("total_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("matched_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("needs_review_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("locked_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ai_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("options", _JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_catalog_category_sync_jobs_status_created",
        "catalog_category_sync_jobs",
        ["status", "created_at"],
    )
    op.create_table(
        "catalog_category_sync_job_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "job_id",
            sa.String(32),
            sa.ForeignKey("catalog_category_sync_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("product_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("layer", sa.String(24), nullable=False, server_default=""),
        sa.Column("description_category_id", sa.Integer(), nullable=True),
        sa.Column("type_id", sa.Integer(), nullable=True),
        sa.Column("confidence", sa.String(16), nullable=False, server_default=""),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("model", sa.String(64), nullable=False, server_default=""),
        sa.Column("prompt_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("error_code", sa.String(48), nullable=False, server_default=""),
        sa.Column("retryable", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("candidates", _JSON, nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("job_id", "position", name="uq_catalog_category_sync_job_item_position"),
    )
    op.create_index(
        "ix_catalog_category_sync_job_items_job",
        "catalog_category_sync_job_items",
        ["job_id", "position"],
    )
    op.create_index(
        "ix_catalog_category_sync_job_items_product",
        "catalog_category_sync_job_items",
        ["product_id", "status"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_catalog_category_sync_job_items_product",
        table_name="catalog_category_sync_job_items",
    )
    op.drop_index(
        "ix_catalog_category_sync_job_items_job",
        table_name="catalog_category_sync_job_items",
    )
    op.drop_table("catalog_category_sync_job_items")
    op.drop_index(
        "ix_catalog_category_sync_jobs_status_created",
        table_name="catalog_category_sync_jobs",
    )
    op.drop_table("catalog_category_sync_jobs")
    with op.batch_alter_table("category_mappings") as batch_op:
        batch_op.drop_column("layer")
        batch_op.drop_column("source_platform")
        batch_op.drop_column("trusted")
        batch_op.drop_column("cache_version")
