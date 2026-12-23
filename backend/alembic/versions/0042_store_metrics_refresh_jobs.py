"""Add durable store metrics refresh jobs.

Revision ID: 0042_store_metrics_refresh_jobs
Revises: 0041_online_product_status_issues
Create Date: 2026-12-23
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0042_store_metrics_refresh_jobs"
down_revision = "0041_online_product_status_issues"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "store_metrics_refresh_jobs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("processed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("succeeded", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("result_json", _JSON, nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_store_metrics_refresh_jobs_scope_status_created_at",
        "store_metrics_refresh_jobs",
        ["scope", "status", "created_at"],
    )
    op.create_index(
        "ix_store_metrics_refresh_jobs_store_id_status_created_at",
        "store_metrics_refresh_jobs",
        ["store_id", "status", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_store_metrics_refresh_jobs_store_id_status_created_at",
        table_name="store_metrics_refresh_jobs",
    )
    op.drop_index(
        "ix_store_metrics_refresh_jobs_scope_status_created_at",
        table_name="store_metrics_refresh_jobs",
    )
    op.drop_table("store_metrics_refresh_jobs")
