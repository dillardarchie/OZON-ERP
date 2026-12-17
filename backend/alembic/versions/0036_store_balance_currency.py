"""add stores.balance_currency (Ozon finance balance original currency)

Revision ID: 0036_store_balance_currency
Revises: 0035_content_optimize_drafts
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_store_balance_currency"
down_revision = "0035_content_optimize_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column("balance_currency", sa.String(length=8), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("stores", "balance_currency")
