"""Persistent content optimization history and batch progress models."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint, false, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...core.database import Base

_JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")


class ContentOptimizeRecord(Base):
    """One durable report per optimization attempt."""

    __tablename__ = "content_optimize_records"
    __table_args__ = (
        Index("ix_content_optimize_records_store_sku", "store_id", "sku"),
        Index("ix_content_optimize_records_score_sync", "score_sync_state", "score_sync_due_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sku: Mapped[str] = mapped_column(String(128), default="", index=True)
    offer_id: Mapped[str] = mapped_column(String(128), default="")
    ozon_product_id: Mapped[str] = mapped_column(String(64), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    flags: Mapped[str] = mapped_column(Text, default="{}")
    report_before: Mapped[str] = mapped_column(Text, default="")
    report_after: Mapped[str] = mapped_column(Text, default="")
    rating_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    rating_after: Mapped[float | None] = mapped_column(Float, nullable=True)
    # 预计优化后分及官方评级自动回读状态（独立于 rating_after 原有语义）。
    score_expected: Mapped[float | None] = mapped_column(Float, nullable=True)
    score_sync_state: Mapped[str] = mapped_column(String(24), default="", server_default="")
    score_sync_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    score_sync_last_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    score_sync_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    score_sync_error: Mapped[str] = mapped_column(Text, default="", server_default="")
    score_sync_settled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    result_note: Mapped[str] = mapped_column(Text, default="")
    session_id: Mapped[str] = mapped_column(String(64), default="")
    error: Mapped[str] = mapped_column(Text, default="")
    points_cost: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class ContentOptimizeGroup(Base):
    """Durable batch group, so progress survives API worker restarts."""

    __tablename__ = "content_optimize_groups"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(24), default="pending")
    total: Mapped[int] = mapped_column(Integer, default=0)
    done: Mapped[int] = mapped_column(Integer, default=0)
    running: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    partial: Mapped[int] = mapped_column(Integer, default=0)
    cancelled: Mapped[int] = mapped_column(Integer, default=0)
    pending_submission: Mapped[int] = mapped_column(Integer, default=0)
    flags: Mapped[str] = mapped_column(Text, default="{}")
    error: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ContentOptimizeItem(Base):
    """Durable per-product batch outcome."""

    __tablename__ = "content_optimize_items"
    __table_args__ = (
        Index("ix_content_optimize_items_group_id", "group_id"),
        Index("ix_content_optimize_items_group_status", "group_id", "status"),
        Index("ix_content_optimize_items_product_id", "product_id"),
        Index("ix_content_optimize_items_store_sku", "store_id", "sku"),
        Index("ix_content_optimize_items_store_offer", "store_id", "offer_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[str] = mapped_column(ForeignKey("content_optimize_groups.id", ondelete="CASCADE"))
    record_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_optimize_records.id", name="fk_content_optimize_items_record_id", ondelete="SET NULL"),
        nullable=True,
    )
    product_id: Mapped[int] = mapped_column(Integer, nullable=False)
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sku: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    image: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="pending")
    note: Mapped[str] = mapped_column(Text, default="")
    warning: Mapped[str] = mapped_column(Text, default="")
    task_id: Mapped[str] = mapped_column(String(64), default="")
    offer_id: Mapped[str] = mapped_column(String(128), default="", server_default="")
    # 逐商品开关快照：批量勾选时各商品缺口不同，共用并集会把无关动作也跑一遍。
    flags: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")
    rating_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    stage: Mapped[str] = mapped_column(String(24), default="queued", server_default="queued")
    previously_optimized: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    claimed_by: Mapped[str] = mapped_column(String(64), default="", server_default="")
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ContentOptimizeProductLock(Base):
    """Short-lived mutual-exclusion lease for one store+offer / store+SKU key.

    Rows are committed before a worker starts and deleted in the worker's
    ``finally`` block; an expired row may be taken over after a crash.
    """

    __tablename__ = "content_optimize_product_locks"

    lock_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    group_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    acquired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ContentOptimizeDraft(Base):
    """Append-only reviewable draft (从草稿到人工确认后单件提交).

    Payload keeps the generated preview document, delivered image manifest,
    validation result, model/usage metadata and the frozen original values
    required for audit/rollback. Drafts never mutate the live Ozon card until
    an explicit confirm call succeeds.
    """

    __tablename__ = "content_optimize_drafts"
    __table_args__ = (
        UniqueConstraint("record_id", "version", name="uq_content_optimize_drafts_record_version"),
        Index("ix_content_optimize_drafts_record_id", "record_id"),
        Index("ix_content_optimize_drafts_status", "status"),
        Index("ix_content_optimize_drafts_create_request_id", "create_request_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    record_id: Mapped[int | None] = mapped_column(
        ForeignKey("content_optimize_records.id", name="fk_content_optimize_drafts_record_id", ondelete="SET NULL"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_review")
    payload: Mapped[dict] = mapped_column(_JSON_TYPE, nullable=False, default=dict)
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    template_version: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    provider: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    model: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    protocol: Mapped[str] = mapped_column(String(32), nullable=False, default="", server_default="")
    usage: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    actual_image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    degrade_reason: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    create_request_id: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    create_request_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    submit_request_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, default="", server_default="")
    submit_result: Mapped[dict | None] = mapped_column(_JSON_TYPE, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    reviewed_by: Mapped[str] = mapped_column(String(128), nullable=False, default="", server_default="")
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
