"""Add online promotion exit audit/idempotency table.

Revision ID: 0038_online_promotion_exits
Revises: 0037_content_optimize_score_sync
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0038_online_promotion_exits"
down_revision = "0037_content_optimize_score_sync"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "online_promotion_exits",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("store_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("online_product_id", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ozon_product_id", sa.String(64), nullable=False, server_default=""),
        sa.Column("offer_id", sa.String(128), nullable=False, server_default=""),
        sa.Column("action_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("action_title", sa.String(255), nullable=False, server_default=""),
        sa.Column("action_type", sa.String(64), nullable=False, server_default=""),
        sa.Column("exit_mode", sa.String(24), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="submitting"),
        sa.Column("request_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("request_payload", _JSON, nullable=True),
        sa.Column("response_payload", _JSON, nullable=True),
        sa.Column("error_code", sa.String(64), nullable=False, server_default=""),
        sa.Column("error_message", sa.Text(), nullable=False, server_default=""),
        sa.Column("operator", sa.String(64), nullable=False, server_default="system"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ux_online_promotion_exits_request_id",
        "online_promotion_exits",
        ["id"],
        unique=True,
    )
    op.create_index(
        "ix_online_promotion_exits_store_product_created",
        "online_promotion_exits",
        ["store_id", "ozon_product_id", "created_at"],
    )
    op.create_index(
        "ix_online_promotion_exits_status",
        "online_promotion_exits",
        ["status"],
    )


def downgrade() -> None:
    op.drop_index("ix_online_promotion_exits_status", table_name="online_promotion_exits")
    op.drop_index(
        "ix_online_promotion_exits_store_product_created",
        table_name="online_promotion_exits",
    )
    op.drop_index("ux_online_promotion_exits_request_id", table_name="online_promotion_exits")
    op.drop_table("online_promotion_exits")
