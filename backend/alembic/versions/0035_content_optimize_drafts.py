"""Add append-only content optimization drafts (reviewable rich content).

Revision ID: 0035_content_optimize_drafts
Revises: 0034_online_product_stocks
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0035_content_optimize_drafts"
down_revision = "0034_online_product_stocks"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "content_optimize_drafts",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("record_id", sa.Integer(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("content_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending_review"),
        sa.Column("payload", _JSON, nullable=False),
        sa.Column("template_id", sa.Integer(), nullable=True),
        sa.Column("template_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("prompt_version", sa.String(64), nullable=False, server_default=""),
        sa.Column("provider", sa.String(64), nullable=False, server_default=""),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("protocol", sa.String(32), nullable=False, server_default=""),
        sa.Column("usage", _JSON, nullable=True),
        sa.Column("actual_image_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("degrade_reason", sa.String(120), nullable=False, server_default=""),
        sa.Column("create_request_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("create_request_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("submit_request_id", sa.String(128), nullable=True, unique=True),
        sa.Column("task_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("submit_result", _JSON, nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_by", sa.String(128), nullable=False, server_default=""),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["record_id"], ["content_optimize_records.id"],
                                name="fk_content_optimize_drafts_record_id", ondelete="SET NULL"),
        sa.UniqueConstraint("record_id", "version", name="uq_content_optimize_drafts_record_version"),
    )
    op.create_index("ix_content_optimize_drafts_record_id", "content_optimize_drafts", ["record_id"])
    op.create_index("ix_content_optimize_drafts_status", "content_optimize_drafts", ["status"])
    op.create_index("ix_content_optimize_drafts_create_request_id", "content_optimize_drafts", ["create_request_id"])


def downgrade() -> None:
    op.drop_index("ix_content_optimize_drafts_create_request_id", table_name="content_optimize_drafts")
    op.drop_index("ix_content_optimize_drafts_status", table_name="content_optimize_drafts")
    op.drop_index("ix_content_optimize_drafts_record_id", table_name="content_optimize_drafts")
    op.drop_table("content_optimize_drafts")
