"""Add expected-score automatic sync fields to content optimization records.

Revision ID: 0036_content_optimize_score_sync
Revises: 0035_content_optimize_drafts
Create Date: 2026-12-17
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0036_content_optimize_score_sync"
down_revision = "0035_content_optimize_drafts"
branch_labels = None
depends_on = None

_INDEX = "ix_content_optimize_records_score_sync"


def upgrade() -> None:
    op.add_column("content_optimize_records", sa.Column("score_expected", sa.Float(), nullable=True))
    op.add_column(
        "content_optimize_records",
        sa.Column("score_sync_state", sa.String(24), nullable=False, server_default=""),
    )
    op.add_column("content_optimize_records", sa.Column("score_sync_due_at", sa.DateTime(), nullable=True))
    op.add_column("content_optimize_records", sa.Column("score_sync_last_at", sa.DateTime(), nullable=True))
    op.add_column(
        "content_optimize_records",
        sa.Column("score_sync_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "content_optimize_records",
        sa.Column("score_sync_error", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column("content_optimize_records", sa.Column("score_sync_settled_at", sa.DateTime(), nullable=True))
    op.create_index(_INDEX, "content_optimize_records", ["score_sync_state", "score_sync_due_at"])


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="content_optimize_records")
    for column in (
        "score_sync_settled_at",
        "score_sync_error",
        "score_sync_attempts",
        "score_sync_last_at",
        "score_sync_due_at",
        "score_sync_state",
        "score_expected",
    ):
        op.drop_column("content_optimize_records", column)
