"""Track every queued task that depends on a store offer reservation."""
from alembic import op
import sqlalchemy as sa

revision = "0050_offer_reservation_claims"
down_revision = "0049_offer_reservations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "offer_reservation_claims",
        sa.Column("store_id", sa.Integer(), primary_key=True),
        sa.Column("offer_id", sa.String(50), primary_key=True),
        sa.Column("task_id", sa.String(32), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.execute(
        "INSERT INTO offer_reservation_claims (store_id, offer_id, task_id) "
        "SELECT store_id, offer_id, task_id FROM offer_reservations"
    )
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            INSERT INTO offer_reservation_claims (store_id, offer_id, task_id)
            SELECT DISTINCT reservation.store_id, reservation.offer_id, task.id
            FROM offer_reservations AS reservation
            JOIN publish_tasks AS task
              ON task.store_id = reservation.store_id
             AND task.product_id = reservation.product_id
            WHERE NOT (
                task.status IN ('failed', 'skipped')
                AND COALESCE(task.progress->>'neverSubmitted', 'false') = 'true'
                AND COALESCE(task.ozon_task_id, '') = ''
                AND COALESCE(jsonb_array_length(task.ozon_product_ids::jsonb), 0) = 0
            )
            ON CONFLICT (store_id, offer_id, task_id) DO NOTHING
        """)


def downgrade():
    check = """
        SELECT 1
        FROM offer_reservation_claims AS claim
        LEFT JOIN offer_reservations AS reservation
          ON reservation.store_id = claim.store_id AND reservation.offer_id = claim.offer_id
        WHERE reservation.task_id IS NULL OR reservation.task_id <> claim.task_id
        UNION ALL
        SELECT 1
        FROM offer_reservation_claims
        GROUP BY store_id, offer_id
        HAVING count(*) > 1
        LIMIT 1
    """
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            DO $$ BEGIN
                LOCK TABLE offer_reservation_claims, offer_reservations IN ACCESS EXCLUSIVE MODE;
                IF EXISTS (""" + check + """) THEN
                    RAISE EXCEPTION 'offer reservation claims contain additional owners and must be resolved before downgrade';
                END IF;
                EXECUTE 'DROP TABLE offer_reservation_claims';
            END $$
        """)
        return
    if op.get_bind().scalar(sa.text(check)):
        raise RuntimeError("offer reservation claims contain additional owners and must be resolved before downgrade")
    op.drop_table("offer_reservation_claims")
