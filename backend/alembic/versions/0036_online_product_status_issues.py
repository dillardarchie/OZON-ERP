"""Add online product status snapshot/issues columns and sync runs table.

Revision ID: 0036_online_product_status_issues
Revises: 0035_content_optimize_drafts
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0036_online_product_status_issues"
down_revision = "0035_content_optimize_drafts"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("online_products", sa.Column("status_checked_at", sa.String(32), nullable=True))
    op.add_column("online_products", sa.Column("status_snapshot", _JSON, nullable=True))
    op.add_column("online_products", sa.Column("issues_json", _JSON, nullable=True))
    op.add_column(
        "online_products",
        sa.Column("issue_level", sa.String(16), nullable=False, server_default=""),
    )
    op.add_column(
        "online_products",
        sa.Column("issue_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "online_products",
        sa.Column("status_sync_error", sa.Text(), nullable=False, server_default=""),
    )

    op.create_table(
        "online_status_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("store_id", sa.Integer(), nullable=True),
        sa.Column("trigger", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("status", sa.String(16), nullable=False, server_default="ok"),
        sa.Column("requested", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("succeeded", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_online_status_sync_runs_store_id", "online_status_sync_runs", ["store_id"])


def downgrade() -> None:
    op.drop_index("ix_online_status_sync_runs_store_id", table_name="online_status_sync_runs")
    op.drop_table("online_status_sync_runs")
    op.drop_column("online_products", "status_sync_error")
    op.drop_column("online_products", "issue_count")
    op.drop_column("online_products", "issue_level")
    op.drop_column("online_products", "issues_json")
    op.drop_column("online_products", "status_snapshot")
    op.drop_column("online_products", "status_checked_at")
