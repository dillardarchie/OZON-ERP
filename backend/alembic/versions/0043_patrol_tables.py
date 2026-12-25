"""Create patrol products, inspection history, protection queue, files and audit log."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0043_patrol_tables"
down_revision = "0042_store_metrics_refresh_jobs"
branch_labels = None
depends_on = None

_JSON = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "patrol_kick_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="queued", nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("done", sa.Integer(), server_default="0", nullable=False),
        sa.Column("fail_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("other_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("items", _JSON, nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id")
    )
    op.create_table(
        "patrol_monitor_tasks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("task_type", sa.String(length=24), nullable=False),
        sa.Column("shop_id", sa.Integer(), nullable=True),
        sa.Column("shop_name", sa.Text(), nullable=True),
        sa.Column("status", sa.Integer(), server_default="0", nullable=False),
        sa.Column("total_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("error_msg", sa.Text(), nullable=True),
        sa.Column("outputs", _JSON, nullable=False),
        sa.Column("request", _JSON, nullable=True),
        sa.Column("active_key", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("active_key"),
        sa.UniqueConstraint("task_id")
    )
    op.create_index(op.f("ix_patrol_monitor_tasks_task_type"), "patrol_monitor_tasks", ["task_type"], unique=False)
    op.create_table(
        "patrol_settings",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", _JSON, nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("key")
    )
    op.create_table(
        "patrol_operation_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=48), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("payload", _JSON, nullable=True),
        sa.Column("result", _JSON, nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key")
    )
    op.create_index(op.f("ix_patrol_operation_logs_action"), "patrol_operation_logs", ["action"], unique=False)
    op.create_table(
        "patrol_products",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("store_pk", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.String(length=64), nullable=True),
        sa.Column("shop_name", sa.Text(), nullable=True),
        sa.Column("online_product_id", sa.Integer(), nullable=True),
        sa.Column("color", sa.Text(), nullable=True),
        sa.Column("filter", sa.String(length=32), nullable=True),
        sa.Column("care_status", sa.String(length=1), server_default="0", nullable=False),
        sa.Column("patrol_status", sa.String(length=1), server_default="0", nullable=False),
        sa.Column("patrol_staos", sa.String(length=1), server_default="0", nullable=False),
        sa.Column("created_patrol", sa.DateTime(), nullable=True),
        sa.Column("patrol_min", sa.Text(), nullable=True),
        sa.Column("patrol_max", sa.Text(), nullable=True),
        sa.Column("card_price", sa.Text(), nullable=True),
        sa.Column("sprice", sa.Text(), nullable=True),
        sa.Column("original_price", sa.Text(), nullable=True),
        sa.Column("patrol_min_value", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("patrol_max_value", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("card_price_value", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("old_price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("min_price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("extra", _JSON, nullable=True),
        sa.Column("product_id", sa.String(length=64), nullable=True),
        sa.Column("sku", sa.String(length=128), nullable=True),
        sa.Column("offer_id", sa.String(length=128), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("image", sa.Text(), nullable=True),
        sa.Column("xh", sa.Text(), nullable=True),
        sa.Column("price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("currency_code", sa.String(length=8), nullable=True),
        sa.Column("patrol_number", sa.Integer(), nullable=True),
        sa.Column("psd_oss_url", sa.Text(), nullable=True),
        sa.Column("psd_disk_url", sa.Text(), nullable=True),
        sa.Column("psd_status", sa.Integer(), nullable=True),
        sa.Column("psd_error_msg", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("online_product_id", name="uq_patrol_online_product"),
        sa.UniqueConstraint("store_pk", "product_id", name="uq_patrol_store_product")
    )
    op.create_index("ix_patrol_store_filter", "patrol_products", ["store_pk", "filter"], unique=False)
    op.create_index("ix_patrol_store_offer", "patrol_products", ["store_pk", "offer_id"], unique=False)
    op.create_table(
        "patrol_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("driver", sa.String(length=24), nullable=False),
        sa.Column("status", sa.String(length=24), server_default="queued", nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("processed", sa.Integer(), server_default="0", nullable=False),
        sa.Column("succeeded", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("hijacked_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("stage", sa.String(length=32), server_default="queued", nullable=False),
        sa.Column("verification", _JSON, nullable=True),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("idempotency_key")
    )
    op.create_index(op.f("ix_patrol_runs_status"), "patrol_runs", ["status"], unique=False)
    op.create_table(
        "patrol_kick_items",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("shop_id", sa.Integer(), nullable=False),
        sa.Column("shop_name", sa.Text(), nullable=True),
        sa.Column("user_shop_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=True),
        sa.Column("sku", sa.String(length=128), nullable=True),
        sa.Column("offer_id", sa.String(length=128), nullable=True),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("image", sa.Text(), nullable=True),
        sa.Column("xh", sa.Text(), nullable=True),
        sa.Column("price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("currency_code", sa.String(length=8), nullable=True),
        sa.Column("patrol_number", sa.Integer(), nullable=True),
        sa.Column("psd_oss_url", sa.Text(), nullable=True),
        sa.Column("psd_disk_url", sa.Text(), nullable=True),
        sa.Column("psd_status", sa.Integer(), nullable=True),
        sa.Column("psd_error_msg", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_shop_id"], ["patrol_products.id"], ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("shop_id", "user_shop_id", name="uq_patrol_kick_item")
    )
    op.create_table(
        "patrol_kick_records",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=False),
        sa.Column("shop_id", sa.Integer(), nullable=True),
        sa.Column("my_sku", sa.String(length=128), nullable=True),
        sa.Column("my_price_rub", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("competitor_sku", sa.String(length=128), nullable=True),
        sa.Column("competitor_url", sa.Text(), nullable=True),
        sa.Column("price_rub", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("reason_code", sa.String(length=32), nullable=False),
        sa.Column("task_config", _JSON, nullable=False),
        sa.Column("reason_message", sa.Text(), nullable=False),
        sa.Column("psd_url", sa.Text(), nullable=True),
        sa.Column("create_time", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("result", sa.String(length=32), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["patrol_kick_runs.id"], ),
        sa.PrimaryKeyConstraint("id")
    )
    op.create_index(op.f("ix_patrol_kick_records_run_id"), "patrol_kick_records", ["run_id"], unique=False)
    op.create_index(op.f("ix_patrol_kick_records_shop_id"), "patrol_kick_records", ["shop_id"], unique=False)
    op.create_table(
        "patrol_psd_files",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("stored_name", sa.String(length=64), nullable=False),
        sa.Column("mime", sa.Text(), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("shop_id", sa.Integer(), nullable=False),
        sa.Column("user_shop_id", sa.Integer(), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=True),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_shop_id"], ["patrol_products.id"], ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("stored_name")
    )
    op.create_table(
        "patrol_run_items",
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("sku", sa.String(length=128), nullable=True),
        sa.Column("status", sa.String(length=24), server_default="pending", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["product_id"], ["patrol_products.id"], ),
        sa.ForeignKeyConstraint(["run_id"], ["patrol_runs.id"], ),
        sa.PrimaryKeyConstraint("run_id", "product_id")
    )
    op.create_table(
        "patrol_snapshots",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.String(length=36), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=False),
        sa.Column("competitor_count", sa.Integer(), nullable=True),
        sa.Column("min_price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("max_price", sa.Numeric(precision=20, scale=4), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("hijacked", sa.Boolean(), nullable=True),
        sa.Column("sellers", _JSON, nullable=True),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("checked_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["patrol_products.id"], ),
        sa.ForeignKeyConstraint(["run_id"], ["patrol_runs.id"], ),
        sa.PrimaryKeyConstraint("id")
    )
    op.create_index("ix_patrol_product_checked", "patrol_snapshots", ["product_id", "checked_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_patrol_product_checked", table_name="patrol_snapshots")
    op.drop_table("patrol_snapshots")
    op.drop_table("patrol_run_items")
    op.drop_table("patrol_psd_files")
    op.drop_index(op.f("ix_patrol_kick_records_shop_id"), table_name="patrol_kick_records")
    op.drop_index(op.f("ix_patrol_kick_records_run_id"), table_name="patrol_kick_records")
    op.drop_table("patrol_kick_records")
    op.drop_table("patrol_kick_items")
    op.drop_index(op.f("ix_patrol_runs_status"), table_name="patrol_runs")
    op.drop_table("patrol_runs")
    op.drop_index("ix_patrol_store_offer", table_name="patrol_products")
    op.drop_index("ix_patrol_store_filter", table_name="patrol_products")
    op.drop_table("patrol_products")
    op.drop_index(op.f("ix_patrol_operation_logs_action"), table_name="patrol_operation_logs")
    op.drop_table("patrol_operation_logs")
    op.drop_table("patrol_settings")
    op.drop_index(op.f("ix_patrol_monitor_tasks_task_type"), table_name="patrol_monitor_tasks")
    op.drop_table("patrol_monitor_tasks")
    op.drop_table("patrol_kick_runs")
