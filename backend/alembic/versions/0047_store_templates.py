"""Add store-scoped Ozon listing settings without backfilling existing rows."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0047_store_templates"
down_revision = "0046_catalog_category_sync"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("sku_code_rules", "video_templates"):
        op.create_table(
            table,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("name", sa.String(120), nullable=False, unique=True),
            sa.Column("config", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
            sa.Column("is_default", sa.Boolean, nullable=False),
            sa.Column("enabled", sa.Boolean, nullable=False),
            sa.Column("version", sa.Integer, nullable=False),
        )
        predicate = sa.column("is_default").is_(True)
        op.create_index(f"uq_{table}_default", table, ["is_default"], unique=True,
                        postgresql_where=predicate, sqlite_where=predicate)
    op.create_table(
        "template_bindings",
        sa.Column("store_id", sa.Integer, sa.ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("sku_id", sa.Integer, sa.ForeignKey("sku_code_rules.id", ondelete="RESTRICT")),
        sa.Column("image_id", sa.Integer, sa.ForeignKey("watermark_templates.id", ondelete="RESTRICT")),
        sa.Column("video_id", sa.Integer, sa.ForeignKey("video_templates.id", ondelete="RESTRICT")),
    )


def downgrade():
    op.drop_table("template_bindings")
    op.drop_table("video_templates")
    op.drop_table("sku_code_rules")
