"""The batch/history link is additive and leaves old batch rows intact."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect


def _revision(name):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / f"{name}.py"
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_optimizer_history_link_upgrade_and_downgrade_preserves_rows():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        _revision("0028_content_optimizer").upgrade()
        _revision("0030_optimizer_progress").upgrade()
        conn.exec_driver_sql("INSERT INTO content_optimize_groups(id) VALUES ('old')")
        conn.exec_driver_sql("INSERT INTO content_optimize_items(group_id, product_id, sku, stage) VALUES ('old', 10, 'sku', 'confirming')")
        conn.exec_driver_sql("INSERT INTO content_optimize_records(id) VALUES (1)")

        revision = _revision("0031_optimizer_batch_record")
        revision.upgrade()
        assert conn.exec_driver_sql("SELECT sku, stage, record_id FROM content_optimize_items").one() == ("sku", "confirming", None)
        fk, = [key for key in inspect(conn).get_foreign_keys("content_optimize_items") if key["constrained_columns"] == ["record_id"]]
        assert fk["referred_table"] == "content_optimize_records" and fk["options"]["ondelete"] == "SET NULL"
        conn.exec_driver_sql("UPDATE content_optimize_items SET record_id=1")
        conn.exec_driver_sql("DELETE FROM content_optimize_records WHERE id=1")
        assert conn.exec_driver_sql("SELECT record_id FROM content_optimize_items").scalar_one() is None

        revision.downgrade()
        assert conn.exec_driver_sql("SELECT sku, stage FROM content_optimize_items").one() == ("sku", "confirming")
        assert "record_id" not in {col["name"] for col in inspect(conn).get_columns("content_optimize_items")}


def test_optimizer_draft_table_upgrade_downgrade_and_restore():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        _revision("0028_content_optimizer").upgrade()
        _revision("0030_optimizer_progress").upgrade()
        _revision("0031_optimizer_batch_record").upgrade()
        conn.exec_driver_sql("INSERT INTO content_optimize_records(id, sku) VALUES (1, 'sku-1')")

        revision = _revision("0035_content_optimize_drafts")
        revision.upgrade()
        columns = {column["name"] for column in inspect(conn).get_columns("content_optimize_drafts")}
        assert {
            "id", "record_id", "version", "source_hash", "content_hash", "status", "payload",
            "template_id", "template_version", "prompt_version", "provider", "model", "protocol",
            "usage", "actual_image_count", "degrade_reason", "create_request_id",
            "create_request_hash", "submit_request_id", "task_id", "submit_result",
            "created_at", "updated_at", "reviewed_by", "reviewed_at",
        }.issubset(columns)
        unique = {constraint["name"]: constraint["column_names"]
                  for constraint in inspect(conn).get_unique_constraints("content_optimize_drafts")}
        assert unique["uq_content_optimize_drafts_record_version"] == ["record_id", "version"]
        fk, = [key for key in inspect(conn).get_foreign_keys("content_optimize_drafts")
               if key["constrained_columns"] == ["record_id"]]
        assert fk["referred_table"] == "content_optimize_records" and fk["options"]["ondelete"] == "SET NULL"
        indexes = {index["name"] for index in inspect(conn).get_indexes("content_optimize_drafts")}
        assert {"ix_content_optimize_drafts_record_id", "ix_content_optimize_drafts_status",
                "ix_content_optimize_drafts_create_request_id"}.issubset(indexes)

        conn.exec_driver_sql(
            "INSERT INTO content_optimize_drafts(record_id, version, payload) VALUES (1, 1, '{\"kind\":\"rich_content\"}')"
        )
        conn.exec_driver_sql(
            "INSERT INTO content_optimize_drafts(record_id, version, payload) VALUES (1, 2, '{\"kind\":\"rich_content\"}')"
        )
        assert conn.exec_driver_sql(
            "SELECT COUNT(*) FROM content_optimize_drafts WHERE record_id=1").scalar_one() == 2
        # Existing record rows survive and deleting a record nulls the reference.
        conn.exec_driver_sql("DELETE FROM content_optimize_records WHERE id=1")
        assert conn.exec_driver_sql(
            "SELECT COUNT(*) FROM content_optimize_drafts WHERE record_id IS NULL").scalar_one() == 2

        revision.downgrade()
        assert "content_optimize_drafts" not in inspect(conn).get_table_names()
        # Existing tables/rows untouched by downgrade.
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM content_optimize_records").scalar_one() == 0

        # Re-upgrade restores a clean table for recovery/rollback.
        revision.upgrade()
        assert "payload" in {column["name"] for column in inspect(conn).get_columns("content_optimize_drafts")}
        conn.exec_driver_sql(
            "INSERT INTO content_optimize_drafts(record_id, version, payload) VALUES (NULL, 1, '{}')"
        )
        assert conn.exec_driver_sql("SELECT version FROM content_optimize_drafts").scalar_one() == 1


def test_optimizer_parallel_columns_and_lock_table_upgrade_downgrade():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        _revision("0028_content_optimizer").upgrade()
        _revision("0030_optimizer_progress").upgrade()
        _revision("0031_optimizer_batch_record").upgrade()
        _revision("0032_optimizer_item_flags").upgrade()
        _revision("0035_content_optimize_drafts").upgrade()
        conn.exec_driver_sql("INSERT INTO content_optimize_groups(id) VALUES ('g-old')")
        conn.exec_driver_sql(
            "INSERT INTO content_optimize_items(group_id, product_id, sku, stage) VALUES ('g-old', 7, 'old-sku', 'queued')"
        )

        revision = _revision("0036_optimizer_parallel")
        revision.upgrade()

        columns = {column["name"]: column for column in inspect(conn).get_columns("content_optimize_items")}
        assert {"store_id", "started_at", "finished_at", "claimed_by", "heartbeat_at"}.issubset(columns)
        assert columns["store_id"]["nullable"] is True and columns["claimed_by"]["nullable"] is False
        row = conn.exec_driver_sql(
            "SELECT product_id, store_id, claimed_by, started_at FROM content_optimize_items"
        ).one()
        assert row == (7, None, "", None)

        indexes = {index["name"] for index in inspect(conn).get_indexes("content_optimize_items")}
        assert {
            "ix_content_optimize_items_group_status",
            "ix_content_optimize_items_store_sku",
            "ix_content_optimize_items_store_offer",
        }.issubset(indexes)
        lock_columns = {column["name"] for column in inspect(conn).get_columns("content_optimize_product_locks")}
        assert lock_columns == {"lock_key", "group_id", "item_id", "acquired_at", "expires_at"}
        pk = inspect(conn).get_pk_constraint("content_optimize_product_locks")
        assert pk["constrained_columns"] == ["lock_key"]
        conn.exec_driver_sql(
            "INSERT INTO content_optimize_product_locks(lock_key, group_id, item_id) VALUES ('store:1:sku:A', 'g', 1)"
        )
        assert conn.exec_driver_sql("SELECT COUNT(*) FROM content_optimize_product_locks").scalar_one() == 1

        revision.downgrade()
        assert "content_optimize_product_locks" not in inspect(conn).get_table_names()
        downgraded = {column["name"] for column in inspect(conn).get_columns("content_optimize_items")}
        assert not ({"store_id", "started_at", "finished_at", "claimed_by", "heartbeat_at"} & downgraded)
        assert "ix_content_optimize_items_group_status" not in {
            index["name"] for index in inspect(conn).get_indexes("content_optimize_items")
        }
        assert conn.exec_driver_sql("SELECT product_id, sku FROM content_optimize_items").one() == (7, "old-sku")

        revision.upgrade()
        assert "content_optimize_product_locks" in inspect(conn).get_table_names()
        assert "store_id" in {column["name"] for column in inspect(conn).get_columns("content_optimize_items")}
