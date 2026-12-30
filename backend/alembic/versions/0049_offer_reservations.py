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
    # Run the lock, emptiness check, and DROP in one PostgreSQL transaction.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            DO $$ BEGIN
                LOCK TABLE offer_reservations IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (SELECT 1 FROM offer_reservations) THEN
                    RAISE EXCEPTION 'offer_reservations is non-empty; preserve its rows before downgrade';
                END IF;
                EXECUTE 'DROP TABLE offer_reservations';
            END $$
        """)
        return
    if op.get_bind().scalar(sa.text("SELECT 1 FROM offer_reservations LIMIT 1")):
        raise RuntimeError("offer_reservations is non-empty; preserve its rows before downgrade")
    op.drop_table("offer_reservations")
