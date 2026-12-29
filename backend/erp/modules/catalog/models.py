"""商品池 ORM 实体（自旧 JSON 文件 + SQLite 表迁入 PG geekozon schema）。

Product 采用"核心字段独立列 + 结构化数据 JSON 列"的设计：
查询字段（标题/状态/分组/来源/类目 ID 等）单独建列，图片、SKU、属性等
结构化数据用 JSON 列，另设 extra 列承接旧数据中的未知字段，保证迁移不丢数据。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...core.database import Base

# 兼容 SQLite/PG 测试：JSONB 仅 PG 可用，统一用 sa.JSON（两者均可）
from sqlalchemy import JSON  # noqa: E402

JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")


class Product(Base):
    __tablename__ = "products"

    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    # 基础信息
    title: Mapped[str] = mapped_column(Text, default="")
    platform: Mapped[str] = mapped_column(String(32), default="ozon")
    status: Mapped[str] = mapped_column(String(16), default="unpublished")  # unpublished/scheduled/published
    price: Mapped[float] = mapped_column(Float, default=0)
    old_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_range: Mapped[str] = mapped_column(String(64), default="")
    currency: Mapped[str] = mapped_column(String(8), default="")
    currency_code: Mapped[str] = mapped_column(String(8), default="")
    original_url: Mapped[str] = mapped_column(Text, default="")
    sku: Mapped[str] = mapped_column(String(128), default="")  # 主 SKU（去重回查用）
    product_id: Mapped[str] = mapped_column(String(64), default="")  # 来源平台商品 ID
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(Text, default="")
    category_id: Mapped[str] = mapped_column(String(64), default="")
    brand: Mapped[str] = mapped_column(String(120), default="")
    # 发布状态
    publish_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    publish_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ozon_product_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 来源
    source_id: Mapped[str] = mapped_column(String(64), default="")
    source_name: Mapped[str] = mapped_column(String(120), default="")
    source_link: Mapped[str] = mapped_column(Text, default="")
    source_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    seller: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE, nullable=True)
    # 类目
    description_category_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    type_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    category_match: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE, nullable=True)
    # 采集箱管理
    grp: Mapped[str] = mapped_column(String(64), default="未分组")  # group
    store: Mapped[str] = mapped_column(String(120), default="")
    store_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assignee: Mapped[str] = mapped_column(String(64), default="")
    note: Mapped[str] = mapped_column(Text, default="")
    claimed_at: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 重量尺寸
    weight: Mapped[str] = mapped_column(String(32), default="")
    weight_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    weight_unit: Mapped[str] = mapped_column(String(8), default="g")
    length: Mapped[float | None] = mapped_column(Float, nullable=True)
    width: Mapped[float | None] = mapped_column(Float, nullable=True)
    height: Mapped[float | None] = mapped_column(Float, nullable=True)
    dimensions: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    # 发布相关
    vat_rate: Mapped[str] = mapped_column(String(16), default="")
    merge_code: Mapped[str] = mapped_column(String(64), default="")
    offer_id: Mapped[str] = mapped_column(String(128), default="")
    package_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    points_for_reviews: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 富内容
    content_type: Mapped[str] = mapped_column(String(32), default="")
    rich_content: Mapped[str] = mapped_column(Text, default="")
    content_evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE, nullable=True)
    scanner_version: Mapped[str] = mapped_column(String(32), default="")
    variant_detail_coverage: Mapped[Any] = mapped_column(JSON_TYPE, nullable=True)
    cover_video_url: Mapped[str] = mapped_column(Text, default="")
    # 结构化 JSON 字段
    images: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    detail_images: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    videos: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    video_list: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    sku_list: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    variants: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    skus: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    attributes: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    sku_attrs: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    source_links: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    barcodes: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    # 未知旧字段收容（rows/parentCategoryId/collectedAt 等历史字段不丢）
    extra: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    # 清洗标记（旧 _cleaned）
    cleaned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class ProductFavorite(Base):
    __tablename__ = "product_favorites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sku: Mapped[str] = mapped_column(String(128), unique=True)
    title: Mapped[str] = mapped_column(Text, default="")
    cover_image: Mapped[str] = mapped_column(Text, default="")
    price_info: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    rule_ids: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    auto_favorite: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class CatalogEnrichmentJob(Base):
    """采集箱 AI 丰富信息 / 评分缺口优化后台任务（持久化）。

    只保存待审核草稿与逐商品结果摘要，不写线上商品；真正写回必须经
    ``POST /api/catalog/enrichment/apply`` 校验并落入 ``products`` 表与审计。
    """

    __tablename__ = "catalog_enrichment_jobs"
    __table_args__ = (
        Index("ix_catalog_enrichment_jobs_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # pending/running/completed/interrupted
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    # manual（AI 丰富信息） / score_optimize（评分缺口一键优化）
    mode: Mapped[str] = mapped_column(String(24), nullable=False, default="manual")
    options: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, nullable=False, default=dict)
    enrich_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    preview_version: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    expected_gain: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class CatalogEnrichmentJobItem(Base):
    """采集箱丰富信息任务逐商品状态与审核草稿摘要。"""

    __tablename__ = "catalog_enrichment_job_items"
    __table_args__ = (
        UniqueConstraint("job_id", "position", name="uq_catalog_enrichment_job_item_position"),
        Index("ix_catalog_enrichment_job_items_job", "job_id", "position"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("catalog_enrichment_jobs.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # pending/running/success/failed/skipped/interrupted
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error_code: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    base_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    score_before: Mapped[float | None] = mapped_column(Float, nullable=True)
    score_after_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    estimated_gain: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    schema_status: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    schema_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    enrich_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    actions: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False, default=list)
    item_options: Mapped[dict[str, Any] | None] = mapped_column(JSON_TYPE, nullable=True)
    suggestions: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False, default=list)
    notes: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CatalogCategorySyncJob(Base):
    """采集箱类目自动同步持久化任务（P1-3）。

    同一时间只允许一个活动任务；重复进入采集箱/导入只会复用活动任务并追加
    需要同步的商品，不重复创建任务，也不触碰已可信匹配或人工锁定商品。
    """

    __tablename__ = "catalog_category_sync_jobs"
    __table_args__ = (
        Index("ix_catalog_category_sync_jobs_status_created", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # pending/running/completed/interrupted
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    # import / selection / collect_page / manual
    trigger: Mapped[str] = mapped_column(String(24), nullable=False, default="collect_page")
    total_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    processed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    matched_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    needs_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ai_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    options: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class CatalogCategorySyncJobItem(Base):
    """类目同步任务逐商品状态与审计信息。"""

    __tablename__ = "catalog_category_sync_job_items"
    __table_args__ = (
        UniqueConstraint("job_id", "position", name="uq_catalog_category_sync_job_item_position"),
        Index("ix_catalog_category_sync_job_items_job", "job_id", "position"),
        Index("ix_catalog_category_sync_job_items_product", "product_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(32), ForeignKey("catalog_category_sync_jobs.id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # pending/running/matched/needs_review/failed/skipped/locked
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    # local / ai_text / ai_vision / existing_valid / manual
    layer: Mapped[str] = mapped_column(String(24), nullable=False, default="")
    description_category_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    type_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    model: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    error_code: Mapped[str] = mapped_column(String(48), nullable=False, default="")
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    candidates: Mapped[list[Any]] = mapped_column(JSON_TYPE, nullable=False, default=list)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class CatalogRichTemplate(Base):
    """采集箱副内容（richContent）生成模板（自定义；内置模板在代码常量中）。

    模板只保存选图/布局/纯文字与风格提示配置，不保存生成结果；内置模板不可
    编辑/删除，可复制为自定义模板；任务创建时以快照写入 job options。
    """

    __tablename__ = "catalog_rich_templates"
    __table_args__ = (
        Index("ix_catalog_rich_templates_builtin_sort", "is_builtin", "sort_order"),
    )

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    # image_text / text_only
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="image_text")
    # main / detail / all / none
    image_source: Mapped[str] = mapped_column(String(16), nullable=False, default="main")
    max_images: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    # auto / chess / roll / text
    layout: Mapped[str] = mapped_column(String(16), nullable=False, default="auto")
    prompt_hint: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class SelectionRule(Base):
    __tablename__ = "selection_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    priority: Mapped[int] = mapped_column(Integer, default=0)
    card_color: Mapped[str] = mapped_column(String(16), default="")
    is_auto_favorite: Mapped[int] = mapped_column(Integer, default=0)
    is_open: Mapped[int] = mapped_column(Integer, default=0)
    conditions: Mapped[list[Any]] = mapped_column(JSON_TYPE, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )
