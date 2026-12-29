"""Add configurable rich-content generation templates for collect-box enrichment.

Revision ID: 0045_catalog_rich_templates
Revises: 0044_catalog_enrichment_jobs
Create Date: 2026-12-29
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0045_catalog_rich_templates"
down_revision = "0044_catalog_enrichment_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "catalog_rich_templates",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False, server_default="image_text"),
        sa.Column("image_source", sa.String(16), nullable=False, server_default="main"),
        sa.Column("max_images", sa.Integer(), nullable=False, server_default="4"),
        sa.Column("layout", sa.String(16), nullable=False, server_default="auto"),
        sa.Column("prompt_hint", sa.Text(), nullable=False, server_default=""),
        sa.Column("is_builtin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("name", name="uq_catalog_rich_templates_name"),
    )
    op.create_index(
        "ix_catalog_rich_templates_builtin_sort",
        "catalog_rich_templates",
        ["is_builtin", "sort_order"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_catalog_rich_templates_builtin_sort",
        table_name="catalog_rich_templates",
    )
    op.drop_table("catalog_rich_templates")
