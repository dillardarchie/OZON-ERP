"""Track every queued task that depends on a store offer reservation."""
from alembic import op
import sqlalchemy as sa

revision = "0050_offer_reservation_claims"
down_revision = "0049_offer_reservations"
branch_labels = None
depends_on = None


def _backfill_sql():
    # Resolve each task once, in the same statement that inserts its claims.
    # Only a missing snapshot (SQL or JSON null) permits progress as evidence.
    return """
        DO $$
        DECLARE
            task record;
            snapshot jsonb;
            entries jsonb;
            expected text;
            expected_count integer;
            offers text[];
            distinct_count integer;
            is_variant boolean;
        BEGIN
            FOR task IN
                SELECT t.id, t.store_id, t.product_id, t.listing_snapshot, t.progress
                FROM publish_tasks AS t
                WHERE t.platform = 'ozon'
                  AND EXISTS (SELECT 1 FROM offer_reservations AS r
                              WHERE r.store_id = t.store_id AND r.product_id = t.product_id)
                  AND NOT (t.status IN ('failed', 'skipped')
                           AND (t.progress::jsonb->'neverSubmitted') IS NOT DISTINCT FROM 'true'::jsonb
                           AND COALESCE(t.ozon_task_id, '') = ''
                           AND COALESCE(t.ozon_product_ids::jsonb, '[]'::jsonb) IN ('[]'::jsonb, 'null'::jsonb))
            LOOP
                snapshot := NULLIF(task.listing_snapshot::jsonb, 'null'::jsonb);
                IF snapshot IS NULL THEN
                    entries := task.progress::jsonb #> '{diagnostics,summary,offerIds}';
                    expected := task.progress #>> '{diagnostics,summary,erpSkuCount}';
                    is_variant := FALSE;
                ELSE
                    entries := snapshot->'variants';
                    expected := snapshot->>'erpSkuCount';
                    is_variant := TRUE;
                    IF entries = '[]'::jsonb THEN
                        entries := jsonb_build_array(snapshot->'singleOfferId');
                        is_variant := FALSE;
                    ELSIF NULLIF(snapshot->>'singleOfferId', '') IS NOT NULL THEN
                        -- A single-product code alongside variants is ambiguous.
                        entries := NULL;
                    END IF;
                END IF;

                -- Keep every raw position. Invalid entries produce NULL and cannot
                -- disappear behind DISTINCT or a smaller declared SKU count.
                SELECT array_agg(code), count(DISTINCT code)
                INTO offers, distinct_count
                FROM (
                    SELECT CASE WHEN jsonb_typeof(value) = 'string'
                                     AND (value #>> '{}') COLLATE "C" ~ '^[ -~]{1,50}$'
                                     AND btrim(value #>> '{}') <> ''
                                THEN value #>> '{}' END AS code
                    FROM (
                        SELECT CASE WHEN NOT is_variant THEN item
                                    WHEN jsonb_typeof(item) = 'object'
                                         AND (item->'offerId' IS NULL OR jsonb_typeof(item->'offerId') = 'string')
                                         AND (item->'skuCode' IS NULL OR jsonb_typeof(item->'skuCode') = 'string')
                                         AND (item->'offerId' IS NULL OR item->'skuCode' IS NULL
                                              OR item->'offerId' = item->'skuCode')
                                    THEN COALESCE(item->'offerId', item->'skuCode') END AS value
                        FROM jsonb_array_elements(
                            CASE WHEN jsonb_typeof(entries) = 'array' THEN entries ELSE '[]'::jsonb END
                        ) AS elements(item)
                    ) AS raw_codes
                ) AS checked_codes;

                -- CASE prevents oversized numeric text from reaching the cast.
                expected_count := CASE
                    WHEN expected ~ '^[0-9]{1,10}$'
                         AND (length(expected) < 10 OR expected <= '2147483647')
                    THEN expected::integer
                    ELSE NULL
                END;

                -- Compare text to avoid leaking malformed counts through cast errors.
                -- A single product can have one offer and zero ERP variants.
                IF distinct_count = 0
                   OR (is_variant AND distinct_count <> cardinality(offers))
                   OR (expected IS NOT NULL AND expected_count IS NULL)
                   OR (expected_count IS NOT NULL AND expected_count <> distinct_count
                       AND NOT (NOT is_variant AND expected_count = 0 AND distinct_count = 1)) THEN
                    RAISE EXCEPTION 'ambiguous legacy offer mapping; task=%', task.id
                        USING ERRCODE = 'P0050';
                END IF;

                INSERT INTO offer_reservation_claims (store_id, offer_id, task_id)
                SELECT r.store_id, r.offer_id, task.id
                FROM offer_reservations AS r
                WHERE r.store_id = task.store_id AND r.product_id = task.product_id
                  AND r.task_id <> task.id AND r.offer_id = ANY(offers)
                ON CONFLICT (store_id, offer_id, task_id) DO NOTHING;
            END LOOP;
        END $$
    """


def _owner_seed_sql():
    return (
        "INSERT INTO offer_reservation_claims (store_id, offer_id, task_id) "
        "SELECT store_id, offer_id, task_id FROM offer_reservations"
    )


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


def _offer_ids_from_snapshot(snapshot):
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("variants"), list):
        return set(), False
    variants = snapshot["variants"]
    offers = set()
    if not variants and not snapshot.get("singleOfferId"):
        return set(), False
    if variants and snapshot.get("singleOfferId") not in (None, ""):
        return set(), False
    for variant in variants:
        if not isinstance(variant, dict):
            return set(), False
        offer_id = variant.get("offerId")
        sku_code = variant.get("skuCode")
        if ("offerId" in variant and not isinstance(offer_id, str)) or (
            "skuCode" in variant and not isinstance(sku_code, str)
        ):
            return set(), False
        if offer_id is not None and sku_code is not None and offer_id != sku_code:
            return set(), False
        offer = offer_id if offer_id is not None else sku_code
        if (not isinstance(offer, str) or not offer or offer.strip() == ""
                or not offer.isascii() or not offer.isprintable() or len(offer) > 50):
            return set(), False
        offers.add(offer)
    if len(offers) != len(variants):
        return set(), False
    if "singleOfferId" in snapshot:
        offer = snapshot.get("singleOfferId")
        if offer not in (None, ""):
            if not isinstance(offer, str) or not offer.isascii() or not offer.isprintable() or len(offer) > 50:
                return set(), False
            offers.add(offer)
    expected = snapshot.get("erpSkuCount")
    if expected is not None:
        try:
            expected = int(expected)
        except (TypeError, ValueError):
            return set(), False
        if expected < 0 or expected != len(variants):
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
    if any(not isinstance(offer, str) or not offer or not offer.isascii()
           or not offer.isprintable() or len(offer) > 50 for offer in values):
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


def _offer_ids_for_task(task):
    snapshot = task.get("listing_snapshot")
    if snapshot is not None:
        return _offer_ids_from_snapshot(snapshot)
    return _offer_ids_from_progress(task.get("progress"))


def _known_never_submitted(task):
    progress = task.get("progress")
    return (
        task.get("status") in ("failed", "skipped")
        and isinstance(progress, dict)
        and progress.get("neverSubmitted") is True
        and not task.get("ozon_task_id")
        and not task.get("ozon_product_ids")
    )


def _validate_legacy_mappings(bind):
    rows = bind.execute(sa.text("""
        SELECT task.id, task.status, task.progress, task.listing_snapshot,
               task.ozon_task_id, task.ozon_product_ids
        FROM offer_reservations AS reservation
        JOIN publish_tasks AS task
          ON task.store_id = reservation.store_id
         AND task.product_id = reservation.product_id
         AND task.platform = 'ozon'
        ORDER BY task.id
    """)).mappings().all()
    for row in rows:
        if _known_never_submitted(row):
            continue
        _, complete = _offer_ids_for_task(row)
        if not complete:
            raise RuntimeError(f"ambiguous legacy offer owner: task={row['id']}")


def upgrade():
    bind = op.get_bind()
    postgres = bind.dialect.name == "postgresql"
    if postgres:
        _lock_legacy_reservations(bind)
    op.create_table(
        "offer_reservation_claims",
        sa.Column("store_id", sa.Integer(), primary_key=True),
        sa.Column("offer_id", sa.String(50), primary_key=True),
        sa.Column("task_id", sa.String(32), primary_key=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.execute(_owner_seed_sql())
    if postgres:
        if not op.get_context().as_sql:
            _validate_legacy_mappings(bind)
        try:
            op.execute(_backfill_sql())
        except sa.exc.DBAPIError as exc:
            # Keep the online migration's RuntimeError contract for ambiguous history.
            if getattr(exc.orig, "sqlstate", None) != "P0050":
                raise
            raise RuntimeError(f"ambiguous legacy offer owner: {exc.orig.diag.message_primary}") from exc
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
