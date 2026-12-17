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


def test_optimizer_score_sync_columns_upgrade_downgrade_preserves_old_rows():
    db = create_engine("sqlite://")
    with db.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        _revision("0028_content_optimizer").upgrade()
        _revision("0030_optimizer_progress").upgrade()
        _revision("0031_optimizer_batch_record").upgrade()
        _revision("0035_content_optimize_drafts").upgrade()
        conn.exec_driver_sql("CREATE TABLE stores (id INTEGER PRIMARY KEY)")
        _revision("0036_store_balance_currency").upgrade()
        conn.exec_driver_sql("INSERT INTO content_optimize_records(id, sku) VALUES (1, 'sku-1')")

        revision = _revision("0037_content_optimize_score_sync")
        assert revision.revision == "0037_content_optimize_score_sync"
        assert revision.down_revision == "0036_store_balance_currency"
        revision.upgrade()
        columns = {column["name"] for column in inspect(conn).get_columns("content_optimize_records")}
        assert {
            "score_expected", "score_sync_state", "score_sync_due_at", "score_sync_last_at",
            "score_sync_attempts", "score_sync_error", "score_sync_settled_at",
        }.issubset(columns)
        indexes = {index["name"]: index["column_names"]
                   for index in inspect(conn).get_indexes("content_optimize_records")}
        assert indexes["ix_content_optimize_records_score_sync"] == ["score_sync_state", "score_sync_due_at"]
        row = conn.exec_driver_sql(
            "SELECT score_expected, score_sync_state, score_sync_attempts, score_sync_error "
            "FROM content_optimize_records WHERE id=1"
        ).one()
        assert row == (None, "", 0, "")
        conn.exec_driver_sql(
            "UPDATE content_optimize_records SET score_expected=77.5, score_sync_state='pending', "
            "score_sync_attempts=1, score_sync_error='x' WHERE id=1"
        )

        revision.downgrade()
        columns = {column["name"] for column in inspect(conn).get_columns("content_optimize_records")}
        assert "score_sync_state" not in columns and "score_expected" not in columns
        indexes = {index["name"] for index in inspect(conn).get_indexes("content_optimize_records")}
        assert "ix_content_optimize_records_score_sync" not in indexes
        assert conn.exec_driver_sql("SELECT sku FROM content_optimize_records WHERE id=1").scalar_one() == "sku-1"

        revision.upgrade()
        assert "score_sync_state" in {
            column["name"] for column in inspect(conn).get_columns("content_optimize_records")
        }
