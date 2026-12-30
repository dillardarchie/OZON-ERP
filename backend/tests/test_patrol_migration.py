"""巡查跟卖 0043 迁移：升级、降级、再升级与唯一约束。"""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

TABLES = {
    "patrol_products",
    "patrol_snapshots",
    "patrol_runs",
    "patrol_run_items",
    "patrol_kick_items",
    "patrol_kick_runs",
    "patrol_kick_records",
    "patrol_psd_files",
    "patrol_monitor_tasks",
    "patrol_settings",
    "patrol_operation_logs",
}


def _revision(name: str):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_patrol_migration_upgrade_downgrade_and_reupgrade():
    revision = _revision("0043_patrol_tables")
    assert revision.revision == "0043_patrol_tables"
    assert revision.down_revision == "0042_store_metrics_refresh_jobs"

    engine = create_engine("sqlite://")
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        revision.upgrade()
        assert set(inspect(conn).get_table_names()) & TABLES == TABLES

        columns = {
            column["name"]: column
            for column in inspect(conn).get_columns("patrol_products")
        }
        assert {
            "id", "store_pk", "store_id", "online_product_id", "product_id", "sku",
            "offer_id", "name", "image", "xh", "color", "filter", "care_status",
            "patrol_status", "patrol_staos", "created_patrol", "patrol_number",
            "patrol_min", "patrol_max", "card_price", "sprice", "original_price",
            "price", "old_price", "min_price", "currency_code",
            "psd_oss_url", "psd_disk_url", "psd_status", "psd_error_msg",
            "extra", "created_at", "updated_at",
        }.issubset(columns)
        assert columns["care_status"]["nullable"] is False
        assert columns["patrol_status"]["nullable"] is False
        assert columns["patrol_staos"]["nullable"] is False

        product_indexes = {
            index["name"]: index["column_names"]
            for index in inspect(conn).get_indexes("patrol_products")
        }
        assert product_indexes["ix_patrol_store_filter"] == ["store_pk", "filter"]
        assert product_indexes["ix_patrol_store_offer"] == ["store_pk", "offer_id"]
        snapshot_indexes = {
            index["name"]: index["column_names"]
            for index in inspect(conn).get_indexes("patrol_snapshots")
        }
        assert snapshot_indexes["ix_patrol_product_checked"] == ["product_id", "checked_at"]

        conn.exec_driver_sql(
            "INSERT INTO patrol_products(store_pk, product_id, sku, name, filter, "
            "care_status, patrol_status, patrol_staos) "
            "VALUES (1, '100', 'SKU-1', 'Demo', 'IN_SALE', '0', '0', '0')"
        )
        conn.exec_driver_sql(
            "INSERT INTO patrol_settings(key, value) VALUES ('kick_config', '{}')"
        )
        with pytest.raises(IntegrityError):
            with conn.begin_nested():
                conn.exec_driver_sql(
                    "INSERT INTO patrol_products(store_pk, product_id, sku, name, filter) "
                    "VALUES (1, '100', 'SKU-dup', 'Dup', 'IN_SALE')"
                )

        revision.downgrade()
        assert set(inspect(conn).get_table_names()) & TABLES == set()

        revision.upgrade()
        assert set(inspect(conn).get_table_names()) & TABLES == TABLES


def test_patrol_migration_is_single_head():
    versions_dir = Path(__file__).resolve().parents[1] / "alembic" / "versions"
    revisions = {}
    for path in versions_dir.glob("*.py"):
        module = _revision(path.stem)
        revisions[module.revision] = module.down_revision
    assert revisions["0043_patrol_tables"] == "0042_store_metrics_refresh_jobs"
    assert revisions["0044_catalog_enrichment_jobs"] == "0043_patrol_tables"
    assert revisions["0045_catalog_rich_templates"] == "0044_catalog_enrichment_jobs"
    assert revisions["0046_catalog_category_sync"] == "0045_catalog_rich_templates"
    referenced = set(revisions.values()) - {None}
    heads = [rev for rev in revisions if rev not in referenced]
    assert revisions["0047_store_templates"] == "0046_catalog_category_sync"
    assert revisions["0048_publish_listing_snapshot"] == "0047_store_templates"
    assert revisions["0049_offer_reservations"] == "0048_publish_listing_snapshot"
    assert heads == ["0050_offer_reservation_claims"]
