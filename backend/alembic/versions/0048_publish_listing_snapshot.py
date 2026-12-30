"""Freeze per-target listing decisions on new publish tasks."""
from alembic import op
import sqlalchemy as sa

revision = "0048_publish_listing_snapshot"
down_revision = "0047_store_templates"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("publish_tasks", sa.Column("listing_snapshot", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("publish_tasks", "listing_snapshot")
