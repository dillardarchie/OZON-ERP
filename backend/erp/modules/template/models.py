"""商品模板 ORM 实体。

对应「设置类」需求：把上架时的可复用配置（标题/图片 AI、水印、库存、发布方式等）
抽成命名模板，供资产库或采集箱上架时选用。参考旧主力 `ozon_publish_template` 设计。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ...core.database import Base

JSON_TYPE = JSON().with_variant(JSONB(), "postgresql")


class ProductTemplate(Base):
    """商品发布模板：一套可复用的上架配置。"""

    __tablename__ = "product_templates"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    enabled: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    note: Mapped[str] = mapped_column(Text, default="")
    # 发布方式与目标
    publish_method: Mapped[str] = mapped_column(String(24), default="api")
    listing_mode: Mapped[str] = mapped_column(String(32), default="match_existing")
    default_stock: Mapped[int] = mapped_column(Integer, default=0)
    # AI 文案
    ai_title_enabled: Mapped[int] = mapped_column(Integer, default=0)
    title_prompt: Mapped[str] = mapped_column(Text, default="")
    # AI 图片
    ai_image_enabled: Mapped[int] = mapped_column(Integer, default=0)
    image_prompt: Mapped[str] = mapped_column(Text, default="")
    image_input_source: Mapped[str] = mapped_column(String(24), default="current")
    # 水印
    watermark_enabled: Mapped[int] = mapped_column(Integer, default=0)
    watermark_template_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 其他可复用配置（价格策略、类目默认值、自定义键值等）
    settings: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class _ListingTemplate:
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    config: Mapped[dict[str, Any]] = mapped_column(JSON_TYPE)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(default=1)


class SkuRule(_ListingTemplate, Base):
    __tablename__ = "sku_code_rules"


class VideoTemplate(_ListingTemplate, Base):
    __tablename__ = "video_templates"


for model in (SkuRule, VideoTemplate):
    Index(f"uq_{model.__tablename__}_default", model.is_default, unique=True,
          postgresql_where=model.is_default.is_(True), sqlite_where=model.is_default.is_(True))


class StoreBinding(Base):
    """One row per Ozon store. A null slot inherits the global default."""
    __tablename__ = "template_bindings"

    store_id: Mapped[int] = mapped_column(ForeignKey("stores.id", ondelete="CASCADE"), primary_key=True)
    sku_id: Mapped[int | None] = mapped_column(ForeignKey("sku_code_rules.id", ondelete="RESTRICT"))
    image_id: Mapped[int | None] = mapped_column(ForeignKey("watermark_templates.id", ondelete="RESTRICT"))
    video_id: Mapped[int | None] = mapped_column(ForeignKey("video_templates.id", ondelete="RESTRICT"))
