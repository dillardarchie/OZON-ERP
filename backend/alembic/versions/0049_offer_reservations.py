"""Retain ownership across ambiguous submissions, retries and mirror lag."""
from alembic import op
import sqlalchemy as sa

revision = "0049_offer_reservations"
down_revision = "0048_publish_listing_snapshot"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "offer_reservations",
        sa.Column("store_id", sa.Integer(), primary_key=True),
        sa.Column("offer_id", sa.String(50), primary_key=True),
        sa.Column("product_id", sa.String(32), nullable=False),
        sa.Column("task_id", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )


def downgrade():
    op.drop_table("offer_reservations")
