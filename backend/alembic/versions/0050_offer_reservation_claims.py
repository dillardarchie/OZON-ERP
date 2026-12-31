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
    expected = snapshot.get("erpSkuCount")
    if expected is not None:
        try:
            expected = int(expected)
        except (TypeError, ValueError):
            return set(), False
        if expected < 0 or len(offers) < expected:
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
    expected = summary.get("erpSkuCount")
    if expected is not None:
        try:
            expected = int(expected)
        except (TypeError, ValueError):
            return set(), False
        if expected < 0 or len(set(values)) < expected:
            return set(), False
    return set(values), True


def _backfill_sql():
    return """
        WITH task_offers AS (
            SELECT task.id AS task_id, task.store_id, task.product_id,
                   COALESCE(variant.value->>'offerId', variant.value->>'skuCode') AS offer_id
            FROM publish_tasks AS task
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(task.listing_snapshot::jsonb->'variants') = 'array'
                     THEN task.listing_snapshot::jsonb->'variants' ELSE '[]'::jsonb END
            ) AS variant(value)
            WHERE jsonb_typeof(variant.value) = 'object'
              AND COALESCE(variant.value->>'offerId', variant.value->>'skuCode') IS NOT NULL
            UNION
            SELECT task.id, task.store_id, task.product_id, task.listing_snapshot::jsonb->>'singleOfferId'
            FROM publish_tasks AS task
            WHERE NULLIF(task.listing_snapshot::jsonb->>'singleOfferId', '') IS NOT NULL
            UNION
            SELECT task.id, task.store_id, task.product_id, offer.value #>> '{}'
            FROM publish_tasks AS task
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(task.progress::jsonb #> '{diagnostics,summary,offerIds}') = 'array'
                     THEN task.progress::jsonb #> '{diagnostics,summary,offerIds}' ELSE '[]'::jsonb END
            ) AS offer(value)
            WHERE jsonb_typeof(offer.value) = 'string'
        )
        INSERT INTO offer_reservation_claims (store_id, offer_id, task_id)
        SELECT DISTINCT reservation.store_id, reservation.offer_id, task.id
        FROM offer_reservations AS reservation
        JOIN publish_tasks AS task
          ON task.store_id = reservation.store_id
         AND task.product_id = reservation.product_id
         AND task.platform = 'ozon'
        JOIN task_offers AS offer
          ON offer.task_id = task.id AND offer.offer_id = reservation.offer_id
        WHERE task.id <> reservation.task_id
          AND NOT (task.status IN ('failed', 'skipped')
                   AND COALESCE(task.progress::jsonb->>'neverSubmitted', 'false') = 'true'
                   AND COALESCE(task.ozon_task_id, '') = ''
                   AND COALESCE(jsonb_array_length(task.ozon_product_ids::jsonb), 0) = 0)
        ON CONFLICT (store_id, offer_id, task_id) DO NOTHING
    """


def _owner_seed_sql():
    return (
        "INSERT INTO offer_reservation_claims (store_id, offer_id, task_id) "
        "SELECT store_id, offer_id, task_id FROM offer_reservations"
    )


def _validate_legacy_mappings_sql():
    return """
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1
                FROM offer_reservations AS reservation
                JOIN publish_tasks AS task
                  ON task.store_id = reservation.store_id
                 AND task.product_id = reservation.product_id
                 AND task.platform = 'ozon'
                WHERE NOT (task.status IN ('failed', 'skipped')
                           AND COALESCE(task.progress::jsonb->>'neverSubmitted', 'false') = 'true'
                           AND COALESCE(task.ozon_task_id, '') = ''
                           AND COALESCE(jsonb_array_length(task.ozon_product_ids::jsonb), 0) = 0)
                  AND (
                    (jsonb_typeof(task.listing_snapshot::jsonb->'variants') = 'array'
                     AND COALESCE((task.listing_snapshot::jsonb->>'erpSkuCount')::integer,
                                  jsonb_array_length(task.listing_snapshot::jsonb->'variants')) <>
                         (SELECT count(DISTINCT COALESCE(v.value->>'offerId', v.value->>'skuCode'))
                          FROM jsonb_array_elements(task.listing_snapshot::jsonb->'variants') AS v(value)))
                    OR (jsonb_typeof(task.progress::jsonb #> '{diagnostics,summary,offerIds}') IS DISTINCT FROM 'array'
                        AND jsonb_typeof(task.listing_snapshot::jsonb->'variants') IS DISTINCT FROM 'array'
                        AND NULLIF(task.listing_snapshot::jsonb->>'singleOfferId', '') IS NULL)
                    OR (COALESCE((task.progress::jsonb #>> '{diagnostics,summary,erpSkuCount}')::integer,
                                 (SELECT count(DISTINCT offer.value #>> '{}')
                                  FROM jsonb_array_elements(
                                      CASE WHEN jsonb_typeof(task.progress::jsonb #> '{diagnostics,summary,offerIds}') = 'array'
                                           THEN task.progress::jsonb #> '{diagnostics,summary,offerIds}' ELSE '[]'::jsonb END
                                  ) AS offer(value))) <>
                        (SELECT count(DISTINCT offer.value #>> '{}')
                         FROM jsonb_array_elements(
                         CASE WHEN jsonb_typeof(task.progress::jsonb #> '{diagnostics,summary,offerIds}') = 'array'
                              THEN task.progress::jsonb #> '{diagnostics,summary,offerIds}' ELSE '[]'::jsonb END
                         ) AS offer(value)))
                    OR (jsonb_typeof(task.listing_snapshot::jsonb->'variants') = 'array'
                        AND jsonb_array_length(task.listing_snapshot::jsonb->'variants') = 0
                        AND NULLIF(task.listing_snapshot::jsonb->>'singleOfferId', '') IS NULL
                        AND jsonb_typeof(task.progress::jsonb #> '{diagnostics,summary,offerIds}') IS DISTINCT FROM 'array')
                  )
            ) THEN
                RAISE EXCEPTION 'ambiguous legacy offer mapping; resolve publish tasks before upgrading';
            END IF;
        END $$
    """


def _create_owner_claim_trigger():
    op.execute("""
        CREATE OR REPLACE FUNCTION ensure_offer_reservation_owner_claim() RETURNS trigger AS $$
        BEGIN
            EXECUTE format(
                'INSERT INTO %I.offer_reservation_claims (store_id, offer_id, task_id) '
                'VALUES ($1, $2, $3) ON CONFLICT (store_id, offer_id, task_id) DO NOTHING',
                TG_TABLE_SCHEMA
            ) USING NEW.store_id, NEW.offer_id, NEW.task_id;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE TRIGGER offer_reservation_owner_claim
        AFTER INSERT OR UPDATE OF store_id, offer_id, task_id ON offer_reservations
        FOR EACH ROW EXECUTE FUNCTION ensure_offer_reservation_owner_claim()
    """)


def _lock_legacy_reservations(bind):
    bind.execute(sa.text("LOCK TABLE offer_reservations IN ACCESS EXCLUSIVE MODE"))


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
        if _known_never_submitted(row):
            continue
        offers, complete = _offer_ids_from_snapshot(row["listing_snapshot"])
        if not complete:
            offers, complete = _offer_ids_from_progress(row["progress"])
        if not complete:
            raise RuntimeError(
                f"ambiguous legacy offer owner: store={row['store_id']} "
                f"offer={row['offer_id']} task={row['id']}"
            )
        if row["id"] != row["owner_task_id"] and row["offer_id"] in offers:
            bind.execute(insert_claim, {
                "store_id": row["store_id"],
                "offer_id": row["offer_id"],
                "task_id": row["id"],
            })


def upgrade():
    if op.get_context().as_sql:
        op.create_table(
            "offer_reservation_claims",
            sa.Column("store_id", sa.Integer(), primary_key=True),
            sa.Column("offer_id", sa.String(50), primary_key=True),
            sa.Column("task_id", sa.String(32), primary_key=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        )
        _lock_legacy_reservations(op.get_bind())
        op.execute(_owner_seed_sql())
        op.execute(_validate_legacy_mappings_sql())
        op.execute(_backfill_sql())
        _create_owner_claim_trigger()
        return
    if op.get_bind().dialect.name == "postgresql":
        _lock_legacy_reservations(op.get_bind())
    op.create_table(
        "offer_reservation_claims",
        sa.Column("store_id", sa.Integer(), primary_key=True),
        sa.Column("offer_id", sa.String(50), primary_key=True),
        sa.Column("task_id", sa.String(32), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.execute(_owner_seed_sql())
    if op.get_bind().dialect.name == "postgresql":
        _backfill_sibling_claims(op.get_bind())
        _create_owner_claim_trigger()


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
                EXECUTE 'DROP TRIGGER IF EXISTS offer_reservation_owner_claim ON offer_reservations';
                EXECUTE 'DROP FUNCTION IF EXISTS ensure_offer_reservation_owner_claim()';
                EXECUTE 'DROP TABLE offer_reservation_claims';
            END $$
        """)
        return
    if op.get_bind().scalar(sa.text(check)):
        raise RuntimeError("offer reservation claims contain additional owners and must be resolved before downgrade")
    op.drop_table("offer_reservation_claims")
