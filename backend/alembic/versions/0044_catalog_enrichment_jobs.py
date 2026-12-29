"""Add durable collect-box enrichment jobs and per-product job items.

Revision ID: 0044_catalog_enrichment_jobs
Revises: 0043_patrol_tables
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0044_catalog_enrichment_jobs"
down_revision = "0043_patrol_tables"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "catalog_enrichment_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("mode", sa.String(24), nullable=False, server_default="manual"),
        sa.Column("options", _JSON, nullable=False),
        sa.Column("enrich_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("preview_version", sa.String(128), nullable=False, server_default=""),
        sa.Column("expected_gain", sa.Float(), nullable=False, server_default="0"),
        sa.Column("note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_catalog_enrichment_jobs_status_created",
        "catalog_enrichment_jobs",
        ["status", "created_at"],
    )
    op.create_table(
        "catalog_enrichment_job_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "job_id",
            sa.String(32),
            sa.ForeignKey("catalog_enrichment_jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("product_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("error_code", sa.String(48), nullable=False, server_default=""),
        sa.Column("title", sa.Text(), nullable=False, server_default=""),
        sa.Column("base_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("score_before", sa.Float(), nullable=True),
        sa.Column("score_after_estimate", sa.Float(), nullable=True),
        sa.Column("estimated_gain", sa.Float(), nullable=False, server_default="0"),
        sa.Column("schema_status", sa.String(48), nullable=False, server_default=""),
        sa.Column("schema_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("enrich_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("actions", _JSON, nullable=False),
        sa.Column("item_options", _JSON, nullable=True),
        sa.Column("suggestions", _JSON, nullable=False),
        sa.Column("notes", _JSON, nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("job_id", "position", name="uq_catalog_enrichment_job_item_position"),
    )
    op.create_index(
        "ix_catalog_enrichment_job_items_job",
        "catalog_enrichment_job_items",
        ["job_id", "position"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_catalog_enrichment_job_items_job",
        table_name="catalog_enrichment_job_items",
    )
    op.drop_table("catalog_enrichment_job_items")
    op.drop_index(
        "ix_catalog_enrichment_jobs_status_created",
        table_name="catalog_enrichment_jobs",
    )
    op.drop_table("catalog_enrichment_jobs")
