"""Track every queued task that depends on a store offer reservation."""
from alembic import op
import sqlalchemy as sa

revision = "0050_offer_reservation_claims"
down_revision = "0049_offer_reservations"
branch_labels = None
depends_on = None


def _offer_ids_from_snapshot(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("variants"), list):
        return set(), False
    offers = set()
    for variant in snapshot["variants"]:
        if not isinstance(variant, dict):
            return set(), False
        offer = variant.get("offerId") or variant.get("skuCode")
        if not isinstance(offer, str) or not offer:
            return set(), False
        offers.add(offer)
    if "singleOfferId" in snapshot:
        offer = snapshot.get("singleOfferId")
        if offer not in (None, ""):
            if not isinstance(offer, str):
                return set(), False
            offers.add(offer)
    elif not offers:
        return set(), False
    return offers, True


def _offer_ids_from_progress(progress):
    if not isinstance(progress, dict):
        return set(), False
    diagnostics = progress.get("diagnostics")
    summary = diagnostics.get("summary") if isinstance(diagnostics, dict) else None
    if not isinstance(summary, dict) or not isinstance(summary.get("offerIds"), list):
        return set(), False
    values = summary["offerIds"]
    if any(not isinstance(offer, str) or not offer for offer in values):
        return set(), False
    return set(values), True


def _known_never_submitted(task):
    progress = task.get("progress")
    return (
        task.get("status") in ("failed", "skipped")
        and isinstance(progress, dict)
        and progress.get("neverSubmitted") is True
        and not task.get("ozon_task_id")
        and not task.get("ozon_product_ids")
    )


def _backfill_sibling_claims(bind):
    rows = bind.execute(sa.text("""
        SELECT reservation.store_id, reservation.offer_id, reservation.task_id AS owner_task_id,
               task.id, task.status, task.progress, task.listing_snapshot,
               task.ozon_task_id, task.ozon_product_ids
        FROM offer_reservations AS reservation
        JOIN publish_tasks AS task
          ON task.store_id = reservation.store_id
         AND task.product_id = reservation.product_id
         AND task.platform = 'ozon'
        ORDER BY reservation.store_id, reservation.offer_id, task.id
    """)).mappings().all()
    insert_claim = sa.text("""
        INSERT INTO offer_reservation_claims (store_id, offer_id, task_id)
        VALUES (:store_id, :offer_id, :task_id)
        ON CONFLICT (store_id, offer_id, task_id) DO NOTHING
    """)
    for row in rows:
        if row["id"] == row["owner_task_id"] or _known_never_submitted(row):
            continue
        offers, complete = _offer_ids_from_snapshot(row["listing_snapshot"])
        if not complete:
            offers, complete = _offer_ids_from_progress(row["progress"])
        if not complete:
            raise RuntimeError(
                f"ambiguous legacy offer owner: store={row['store_id']} "
                f"offer={row['offer_id']} task={row['id']}"
            )
        if row["offer_id"] in offers:
            bind.execute(insert_claim, {
                "store_id": row["store_id"],
                "offer_id": row["offer_id"],
                "task_id": row["id"],
            })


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
        _backfill_sibling_claims(op.get_bind())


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
