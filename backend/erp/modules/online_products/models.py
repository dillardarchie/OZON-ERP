"""在线商品 ORM 实体（自旧 SQLite 表迁入 PG geekozon schema）。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, Index, Integer, JSON, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...core.database import Base

# PG 用 JSONB，其它方言（测试用 SQLite）退回通用 JSON，保证 create_all 可建表。
JSONField = JSON().with_variant(JSONB, "postgresql")


class OnlineProduct(Base):
    """从 Ozon 店铺同步的在售商品（本地镜像 + 展示字段）。"""

    __tablename__ = "online_products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sku: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    image: Mapped[str] = mapped_column(Text, default="")
    grp: Mapped[str] = mapped_column(String(64), default="未分组")
    rating: Mapped[str] = mapped_column(String(32), default="")
    content_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    content_groups: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    price_detail: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    stocks_json: Mapped[list | None] = mapped_column(JSONField, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="reviewing")
    price: Mapped[float] = mapped_column(Float, default=0)
    original_price: Mapped[float] = mapped_column(Float, default=0)
    sales: Mapped[int] = mapped_column(Integer, default=0)
    stock: Mapped[int] = mapped_column(Integer, default=0)
    category: Mapped[str] = mapped_column(String(255), default="")
    store: Mapped[str] = mapped_column(String(120), default="")
    publisher: Mapped[str] = mapped_column(String(64), default="")
    time: Mapped[str] = mapped_column(String(32), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    source_id: Mapped[str] = mapped_column(String(64), default="")
    product_id: Mapped[str] = mapped_column(String(64), default="")
    merge_no: Mapped[str] = mapped_column(String(64), default="")
    sku_id: Mapped[str] = mapped_column(String(64), default="")
    platform_sku: Mapped[str] = mapped_column(String(128), default="")
    source_link: Mapped[str] = mapped_column(Text, default="")
    source_name: Mapped[str] = mapped_column(String(255), default="")
    ozon_product_id: Mapped[str] = mapped_column(String(64), default="")
    ozon_offer_id: Mapped[str] = mapped_column(String(128), default="")
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ozon_status: Mapped[str] = mapped_column(String(32), default="")
    last_synced_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 状态与问题快照（只读，由状态解析器写入，不进入 EDITABLE_FIELDS）
    status_checked_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status_snapshot: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    issues_json: Mapped[list | None] = mapped_column(JSONField, nullable=True)
    issue_level: Mapped[str] = mapped_column(String(16), default="")
    issue_count: Mapped[int] = mapped_column(Integer, default=0)
    status_sync_error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class OnlineStatusSyncRun(Base):
    """店铺级状态同步批次记录（失败/未更新店铺解释与审计）。"""

    __tablename__ = "online_status_sync_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    trigger: Mapped[str] = mapped_column(String(16), default="manual")
    status: Mapped[str] = mapped_column(String(16), default="ok")
    requested: Mapped[int] = mapped_column(Integer, default=0)
    succeeded: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    error_message: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OnlineAttributeEdit(Base):
    """Durable request and platform/readback results for a scoped attribute update."""

    __tablename__ = "online_attribute_edits"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    store_id: Mapped[int] = mapped_column(Integer)
    request_hash: Mapped[str] = mapped_column(String(64))
    task_id: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))
    message: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list] = mapped_column(JSONField)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


class OnlinePromotionExit(Base):
    """促销退出请求/审计记录（幂等主键 = 前端生成的 requestId）。"""

    __tablename__ = "online_promotion_exits"
    __table_args__ = (
        Index("ux_online_promotion_exits_request_id", "id", unique=True),
        Index(
            "ix_online_promotion_exits_store_product_created",
            "store_id",
            "ozon_product_id",
            "created_at",
        ),
        Index("ix_online_promotion_exits_status", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    store_id: Mapped[int] = mapped_column(Integer, default=0)
    online_product_id: Mapped[int] = mapped_column(Integer, default=0)
    ozon_product_id: Mapped[str] = mapped_column(String(64), default="")
    offer_id: Mapped[str] = mapped_column(String(128), default="")
    action_id: Mapped[str] = mapped_column(String(32), default="")
    action_title: Mapped[str] = mapped_column(String(255), default="")
    action_type: Mapped[str] = mapped_column(String(64), default="")
    exit_mode: Mapped[str] = mapped_column(String(24), default="")
    status: Mapped[str] = mapped_column(String(24), default="submitting")
    request_hash: Mapped[str] = mapped_column(String(64), default="")
    request_payload: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    response_payload: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    error_code: Mapped[str] = mapped_column(String(64), default="")
    error_message: Mapped[str] = mapped_column(Text, default="")
    operator: Mapped[str] = mapped_column(String(64), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class OnlineSyncJob(Base):
    """DB 持久化的在线商品后台同步任务（products 商品全量 / ratings 内容评级）。"""

    __tablename__ = "online_sync_jobs"
    __table_args__ = (
        Index("ix_online_sync_jobs_kind_status_created_at", "kind", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unrated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    orphan_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    result_json: Mapped[dict | None] = mapped_column(JSONField, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
