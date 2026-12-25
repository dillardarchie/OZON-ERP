from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import ForeignKey, Index, JSON, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, validates

from ...core.database import Base

JSONField = JSON().with_variant(JSONB(), "postgresql")
Money = Numeric(20, 4)


def amount(value) -> Decimal | None:
    """报价原文另存，仅接受完整金额，避免把区间、分期等误作数值。"""
    text = "".join(str(value).split()).replace(",", ".")
    match = re.fullmatch(r"(?:₽|RUB)?(\d{1,16}(?:\.\d{1,4})?)(?:₽|RUB|руб\.?)?", text, re.I)
    return Decimal(match[1]) if match else None


def new_id() -> str:
    return str(uuid4())


class Timestamps:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class ProductFields:
    product_id: Mapped[str | None] = mapped_column(String(64))
    sku: Mapped[str | None] = mapped_column(String(128))
    offer_id: Mapped[str | None] = mapped_column(String(128))
    name: Mapped[str | None] = mapped_column(Text)
    image: Mapped[str | None] = mapped_column(Text)
    xh: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal | None] = mapped_column(Money)
    currency_code: Mapped[str | None] = mapped_column(String(8))
    patrol_number: Mapped[int | None]
    psd_oss_url: Mapped[str | None] = mapped_column(Text)
    psd_disk_url: Mapped[str | None] = mapped_column(Text)
    psd_status: Mapped[int | None]
    psd_error_msg: Mapped[str | None] = mapped_column(Text)


class PatrolProduct(ProductFields, Timestamps, Base):
    __tablename__ = "patrol_products"
    __table_args__ = (
        UniqueConstraint("store_pk", "product_id", name="uq_patrol_store_product"),
        UniqueConstraint("online_product_id", name="uq_patrol_online_product"),
        Index("ix_patrol_store_filter", "store_pk", "filter"),
        Index("ix_patrol_store_offer", "store_pk", "offer_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    store_pk: Mapped[int]
    store_id: Mapped[str | None] = mapped_column(String(64))
    shop_name: Mapped[str | None] = mapped_column(Text)
    online_product_id: Mapped[int | None]
    color: Mapped[str | None] = mapped_column(Text)
    filter: Mapped[str | None] = mapped_column(String(32))
    care_status: Mapped[str] = mapped_column(String(1), server_default="0")
    patrol_status: Mapped[str] = mapped_column(String(1), server_default="0")
    patrol_staos: Mapped[str] = mapped_column(String(1), server_default="0")
    created_patrol: Mapped[datetime | None]
    patrol_min: Mapped[str | None] = mapped_column(Text)
    patrol_max: Mapped[str | None] = mapped_column(Text)
    card_price: Mapped[str | None] = mapped_column(Text)
    sprice: Mapped[str | None] = mapped_column(Text)
    original_price: Mapped[str | None] = mapped_column(Text)
    patrol_min_value: Mapped[Decimal | None] = mapped_column(Money)
    patrol_max_value: Mapped[Decimal | None] = mapped_column(Money)
    card_price_value: Mapped[Decimal | None] = mapped_column(Money)
    old_price: Mapped[Decimal | None] = mapped_column(Money)
    min_price: Mapped[Decimal | None] = mapped_column(Money)
    extra: Mapped[dict | None] = mapped_column(JSONField)

    @validates("patrol_min", "patrol_max", "card_price")
    def _index_price(self, key, value):
        setattr(self, f"{key}_value", amount(value))
        return value


class PatrolRun(Timestamps, Base):
    __tablename__ = "patrol_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    scope: Mapped[str] = mapped_column(String(16))
    driver: Mapped[str] = mapped_column(String(24))
    status: Mapped[str] = mapped_column(String(24), server_default="queued", index=True)
    total: Mapped[int]
    processed: Mapped[int] = mapped_column(server_default="0")
    succeeded: Mapped[int] = mapped_column(server_default="0")
    failed_count: Mapped[int] = mapped_column(server_default="0")
    hijacked_count: Mapped[int] = mapped_column(server_default="0")
    stage: Mapped[str] = mapped_column(String(32), server_default="queued")
    verification: Mapped[dict | None] = mapped_column(JSONField)
    message: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text)
    # 终态释放活动范围键，允许下一轮重新巡查。
    idempotency_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class PatrolRunItem(Base):
    __tablename__ = "patrol_run_items"

    run_id: Mapped[str] = mapped_column(ForeignKey("patrol_runs.id"), primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("patrol_products.id"), primary_key=True)
    sku: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(24), server_default="pending")
    error: Mapped[str | None] = mapped_column(Text)


class PatrolSnapshot(Base):
    __tablename__ = "patrol_snapshots"
    __table_args__ = (Index("ix_patrol_product_checked", "product_id", "checked_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("patrol_runs.id"))
    product_id: Mapped[int] = mapped_column(ForeignKey("patrol_products.id"))
    competitor_count: Mapped[int | None]
    min_price: Mapped[Decimal | None] = mapped_column(Money)
    max_price: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str | None] = mapped_column(String(8))
    hijacked: Mapped[bool | None]
    sellers: Mapped[list | None] = mapped_column(JSONField)
    status: Mapped[str] = mapped_column(String(24))
    error: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PatrolKickItem(ProductFields, Timestamps, Base):
    __tablename__ = "patrol_kick_items"
    __table_args__ = (UniqueConstraint("shop_id", "user_shop_id", name="uq_patrol_kick_item"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    shop_id: Mapped[int]
    shop_name: Mapped[str | None] = mapped_column(Text)
    user_shop_id: Mapped[int] = mapped_column(ForeignKey("patrol_products.id"))


class PatrolKickRun(Timestamps, Base):
    __tablename__ = "patrol_kick_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    status: Mapped[str] = mapped_column(String(24), server_default="queued")
    total: Mapped[int]
    done: Mapped[int] = mapped_column(server_default="0")
    fail_count: Mapped[int] = mapped_column(server_default="0")
    other_count: Mapped[int] = mapped_column(server_default="0")
    items: Mapped[list] = mapped_column(JSONField, default=list)
    message: Mapped[str | None] = mapped_column(Text)
    finished_at: Mapped[datetime | None]


class PatrolKickRecord(Base):
    __tablename__ = "patrol_kick_records"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("patrol_kick_runs.id"), index=True)
    shop_id: Mapped[int | None] = mapped_column(index=True)
    my_sku: Mapped[str | None] = mapped_column(String(128))
    my_price_rub: Mapped[Decimal | None] = mapped_column(Money)
    competitor_sku: Mapped[str | None] = mapped_column(String(128))
    competitor_url: Mapped[str | None] = mapped_column(Text)
    price_rub: Mapped[Decimal | None] = mapped_column(Money)
    reason_code: Mapped[str] = mapped_column(String(32))
    task_config: Mapped[dict] = mapped_column(JSONField)
    reason_message: Mapped[str] = mapped_column(Text)
    psd_url: Mapped[str | None] = mapped_column(Text)
    create_time: Mapped[datetime] = mapped_column(server_default=func.now())
    result: Mapped[str] = mapped_column(String(32))


class PatrolPsdFile(Base):
    __tablename__ = "patrol_psd_files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    filename: Mapped[str] = mapped_column(Text)
    stored_name: Mapped[str] = mapped_column(String(64), unique=True)
    mime: Mapped[str] = mapped_column(Text)
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    shop_id: Mapped[int]
    user_shop_id: Mapped[int] = mapped_column(ForeignKey("patrol_products.id"))
    product_id: Mapped[str | None] = mapped_column(String(64))
    url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class PatrolMonitorTask(Timestamps, Base):
    __tablename__ = "patrol_monitor_tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[str] = mapped_column(String(36), unique=True, default=new_id)
    task_type: Mapped[str] = mapped_column(String(24), index=True)
    shop_id: Mapped[int | None]
    shop_name: Mapped[str | None] = mapped_column(Text)
    status: Mapped[int] = mapped_column(server_default="0")
    total_count: Mapped[int] = mapped_column(server_default="0")
    completed_count: Mapped[int] = mapped_column(server_default="0")
    error_msg: Mapped[str | None] = mapped_column(Text)
    outputs: Mapped[list] = mapped_column(JSONField, default=list)
    request: Mapped[dict | None] = mapped_column(JSONField)
    active_key: Mapped[str | None] = mapped_column(String(64), unique=True)


class PatrolSetting(Base):
    __tablename__ = "patrol_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict] = mapped_column(JSONField, default=dict)
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class PatrolOperationLog(Base):
    __tablename__ = "patrol_operation_logs"

    id: Mapped[int] = mapped_column(primary_key=True)
    action: Mapped[str] = mapped_column(String(48), index=True)
    status: Mapped[str] = mapped_column(String(24))
    message: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict | None] = mapped_column(JSONField)
    result: Mapped[dict | None] = mapped_column(JSONField)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    request_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
