"""Store-scoped listing settings. Store identifiers here are local stores.id values."""
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...shared.platform_sku import OfferRule
from ..media.images import is_public_media_url
from ..media.models import WatermarkTemplate
from .models import SkuRule, StoreBinding, VideoTemplate

Kind = Literal["sku", "image", "video"]
MODELS = {"sku": SkuRule, "image": WatermarkTemplate, "video": VideoTemplate}


class VideoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["slideshow"] = "slideshow"
    preset: Literal["9:16", "1:1", "16:9"]
    durationSec: int = Field(ge=5, le=30)
    maxImages: int = Field(ge=1, le=8)


class ImageOptions(BaseModel):
    model_config = ConfigDict(strict=True)
    opacity: float = Field(default=0.5, gt=0, le=1)
    scale: float = Field(default=0.15, gt=0, le=1)
    fontSize: float = Field(default=24, gt=0, le=512)


class ImageConfig(BaseModel):
    # Validate engine switches while keeping the editor's additional display fields.
    model_config = ConfigDict(strict=True)
    kind: Literal["watermark", "retouch"] = "watermark"
    enabled: bool = True
    enableWatermark: bool = False
    watermarkType: Literal["text", "image"] = "text"
    textWatermark: str = ""
    watermarkOptions: ImageOptions = Field(default_factory=ImageOptions)
    enableZoom: bool = False
    zoomScale: float = Field(default=1.2, ge=1, le=5)
    enableBorder: bool = False
    enablePixelPerturbation: bool = False
    enableAspectRatio: bool = False
    aspectRatioWidth: float = Field(default=1, gt=0, le=100)
    aspectRatioHeight: float = Field(default=1, gt=0, le=100)
    outputFormat: Literal["jpg", "jpeg", "png", "webp"] = "webp"


def validate_image(config: dict) -> None:
    image = ImageConfig.model_validate(config)
    if not image.enabled:
        raise ValueError("图片模板已停用")
    if not any((image.enableWatermark, image.enableZoom, image.enableBorder,
                image.enablePixelPerturbation, image.enableAspectRatio, config.get("outputFormat"))):
        raise ValueError("请启用水印或改图操作")
    if image.enableWatermark and image.watermarkType == "text" and not image.textWatermark.strip():
        raise ValueError("水印文本为空")
    if image.enableWatermark and image.watermarkType == "image":
        check_asset(config.get("imageWatermarkUrl") or config.get("watermarkOptions", {}).get("imageWatermarkUrl"))
    if image.enableBorder and config.get("customBorderUrl"):
        check_asset(config["customBorderUrl"])


def check_asset(url):
    if isinstance(url, str) and url.startswith(("data:image/", "/uploads/", "/api/media/files/")):
        return
    if not isinstance(url, str) or not is_public_media_url(url) or "/api/image_proxy" in url:
        raise ValueError("图片素材地址无效")


def validated_config(kind: Kind, config: dict):
    try:
        if kind == "image":
            validate_image(config)
            return dict(config)
        schema = OfferRule if kind == "sku" else VideoConfig
        return schema.model_validate(config).model_dump()
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(map(str, first["loc"]))
        raise ValueError(f"模板配置错误 {field} {first['msg']}") from exc


@dataclass(frozen=True)
class Selection:
    source: str
    template_id: int | None = None
    name: str = ""
    config: dict | None = None
    version: int | None = None


def resolve(session: Session, store_id: int | None, kind: Kind) -> Selection:
    model = MODELS[kind]
    binding = session.get(StoreBinding, store_id) if store_id else None
    target = getattr(binding, f"{kind}_id", None)
    if target is not None:
        row = session.get(model, target)
        if row is None or not getattr(row, "enabled", True):
            raise ValueError(f"{kind} 店铺绑定失效，请解绑或重新绑定")
    elif kind == "image":
        from ..media.service import list_templates, template_kind
        enabled = [row for row in list_templates(session) if (row.config or {}).get("enabled", True)]
        retouch = [row for row in enabled if template_kind(row.config) == "retouch"]
        # Preserve the legacy pool choice: watermark is used only without retouch templates.
        default = next((row for row in retouch or enabled if row.is_default), None)
        if default is None:
            return Selection("system")
        return Selection("default", default.id, default.name, dict(default.config or {}))
    else:
        row = session.scalar(select(model).where(model.is_default.is_(True), model.enabled.is_(True))
                             .order_by(model.id).limit(1))
        if row is None:
            return Selection("system")
    try:
        config = validated_config(kind, row.config)
    except ValueError as exc:
        raise ValueError(f"{kind} 模板「{row.name}」失效，请检查配置或解绑。{exc}") from exc
    return Selection("store" if target is not None else "default", row.id, row.name, config, getattr(row, "version", None))


def offer_rule(session: Session, store_id) -> OfferRule | None:
    if session is None:
        return None
    if isinstance(store_id, str) and store_id:
        from ..store.service import resolve_store
        store = resolve_store(session, store_id)
        store_id = store.id if store else None
    config = resolve(session, store_id, "sku").config
    return OfferRule.model_validate(config) if config else None


def is_bound(session, kind: Kind, template_id: int) -> bool:
    column = getattr(StoreBinding, f"{kind}_id")
    return session.scalar(select(StoreBinding.store_id).where(column == template_id).limit(1)) is not None
