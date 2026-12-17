"""Add parallel optimizer item metadata and product/SKU lock leases.

Revision ID: 0036_optimizer_parallel
Revises: 0035_content_optimize_drafts
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_optimizer_parallel"
down_revision = "0035_content_optimize_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("content_optimize_items") as table:
        table.add_column(sa.Column("store_id", sa.Integer(), nullable=True))
        table.add_column(sa.Column("started_at", sa.DateTime(), nullable=True))
        table.add_column(sa.Column("finished_at", sa.DateTime(), nullable=True))
        table.add_column(sa.Column("claimed_by", sa.String(64), nullable=False, server_default=""))
        table.add_column(sa.Column("heartbeat_at", sa.DateTime(), nullable=True))

    op.create_index("ix_content_optimize_items_group_status", "content_optimize_items", ["group_id", "status"])
    op.create_index("ix_content_optimize_items_store_sku", "content_optimize_items", ["store_id", "sku"])
    op.create_index("ix_content_optimize_items_store_offer", "content_optimize_items", ["store_id", "offer_id"])

    op.create_table(
        "content_optimize_product_locks",
        sa.Column("lock_key", sa.String(160), primary_key=True),
        sa.Column("group_id", sa.String(32), nullable=True),
        sa.Column("item_id", sa.Integer(), nullable=True),
        sa.Column("acquired_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("content_optimize_product_locks")
    op.drop_index("ix_content_optimize_items_store_offer", table_name="content_optimize_items")
    op.drop_index("ix_content_optimize_items_store_sku", table_name="content_optimize_items")
    op.drop_index("ix_content_optimize_items_group_status", table_name="content_optimize_items")
    with op.batch_alter_table("content_optimize_items") as table:
        table.drop_column("heartbeat_at")
        table.drop_column("claimed_by")
        table.drop_column("finished_at")
        table.drop_column("started_at")
        table.drop_column("store_id")
