"""Store defaults, binding changes and side-effect-free offer preview."""
from copy import deepcopy
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.database import get_session
from ...shared.platform_sku import OfferRule, prepare_store_offers, single_offer_id
from ..catalog import service as catalog
from ..store.models import Store
from .listing import MODELS, Kind, is_bound, resolve, validated_config
from .models import StoreBinding

router = APIRouter(prefix="/listing")
DB = Annotated[Session, Depends(get_session)]
Editable = Literal["sku", "video"]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class TemplateInput(Body):
    name: str = Field(min_length=1, max_length=120)
    config: dict
    enabled: bool = True
    isDefault: bool = False


class BindingInput(Body):
    templateId: PositiveInt
    replace: bool = False
    expectedId: PositiveInt | None = None


class Preview(Body):
    config: OfferRule
    productId: str | None = Field(default=None, min_length=1, max_length=32)
    previewToken: str | None = Field(default=None, min_length=1, max_length=64)
    skus: list[dict] | None = Field(default=None, min_length=1, max_length=500)


def flush(session):
    try:
        session.flush()
    except IntegrityError as exc:
        raise HTTPException(409, "名称重复或绑定已变更，请刷新后重试") from exc


def dto(row):
    return {"id": row.id, "name": row.name, "config": row.config, "enabled": row.enabled,
            "isDefault": row.is_default, "version": row.version}


def locked(session, model, pk):
    row = session.get(model, pk, with_for_update=True)
    if row is None:
        raise HTTPException(404, "店铺或模板不存在")
    return row


@router.post("/sku/preview")
def preview(body: Preview, session: DB):
    if body.productId:
        product = catalog.find_by_id(session, body.productId)
        if not product:
            raise HTTPException(404, "商品不存在")
    elif body.skus:
        product = {"id": body.previewToken or uuid4().hex, "skus": body.skus}
    else:
        raise HTTPException(422, "请填写商品 ID 或示例变体")
    try:
        rows = prepare_store_offers(deepcopy(product), body.config)
        if not rows:
            rows = [{"offerId": single_offer_id(product, body.config)}]
        return {"skus": rows if not body.productId else [{"offerId": row["offerId"], "skuCode": row["offerId"]} for row in rows],
                "previewToken": None if body.productId else product["id"]}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/library/{kind}")
def library(kind: Editable, session: DB):
    model = MODELS[kind]
    return {"list": [dto(row) for row in session.scalars(select(model).order_by(model.id))]}


def save(session, kind, body, pk=None):
    model = MODELS[kind]
    try:
        config = validated_config(kind, body.config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if body.isDefault and not body.enabled:
        raise HTTPException(422, "默认模板必须启用")
    if pk:
        row = locked(session, model, pk)
        if not body.enabled and is_bound(session, kind, pk):
            raise HTTPException(409, "请先解除店铺绑定")
    else:
        row = model()
    if body.isDefault:
        session.execute(update(model).where(model.is_default.is_(True), model.id != pk)
                        .values(is_default=False, version=model.version + 1))
    row.name, row.config = body.name, config
    row.is_default, row.enabled = body.isDefault, body.enabled
    row.version = (row.version or 0) + 1
    session.add(row)
    flush(session)
    return dto(row)


@router.post("/library/{kind}")
def create(kind: Editable, body: TemplateInput, session: DB):
    return save(session, kind, body)


@router.put("/library/{kind}/{pk}")
def change(kind: Editable, pk: PositiveInt, body: TemplateInput, session: DB):
    return save(session, kind, body, pk)


@router.delete("/library/{kind}/{pk}")
def remove(kind: Editable, pk: PositiveInt, session: DB):
    row = locked(session, MODELS[kind], pk)
    if is_bound(session, kind, pk):
        raise HTTPException(409, "请先解除店铺绑定")
    session.delete(row)
    flush(session)
    return {"message": "删除成功"}


@router.get("/stores")
def stores(session: DB):
    stmt = (select(Store.id, Store.alias, Store.store_id, StoreBinding)
            .outerjoin(StoreBinding, StoreBinding.store_id == Store.id).order_by(Store.id))
    return {"list": [{"id": pk, "name": alias or external,
                      "bindings": {kind: getattr(binding, f"{kind}_id", None) for kind in MODELS}}
                     for pk, alias, external, binding in session.execute(stmt)]}


@router.get("/stores/{store_id}/{kind}")
def effective(store_id: PositiveInt, kind: Kind, session: DB):
    if session.scalar(select(Store.id).where(Store.id == store_id)) is None:
        raise HTTPException(404, "店铺不存在")
    try:
        return resolve(session, store_id, kind)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.put("/stores/{store_id}/{kind}")
def bind(store_id: PositiveInt, kind: Kind, body: BindingInput, session: DB):
    locked(session, Store, store_id)
    template = locked(session, MODELS[kind], body.templateId)
    if not getattr(template, "enabled", True):
        raise HTTPException(422, "模板已停用")
    try:
        validated_config(kind, template.config)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    binding = session.get(StoreBinding, store_id) or StoreBinding(store_id=store_id)
    key = f"{kind}_id"
    current = getattr(binding, key)
    if current != body.templateId and ((current is not None and not body.replace)
                                      or (body.expectedId is not None and body.expectedId != current)):
        raise HTTPException(409, {"message": "店铺绑定已存在或已变更，请刷新确认", "currentId": current})
    setattr(binding, key, body.templateId)
    session.add(binding)
    flush(session)
    return {"templateId": body.templateId}


@router.delete("/stores/{store_id}/{kind}")
def unbind(store_id: PositiveInt, kind: Kind, session: DB, expectedId: PositiveInt | None = None):
    locked(session, Store, store_id)
    binding = session.get(StoreBinding, store_id)
    key = f"{kind}_id"
    if expectedId and getattr(binding, key, None) != expectedId:
        raise HTTPException(409, "店铺绑定已变更，请刷新确认")
    if binding:
        setattr(binding, key, None)
        flush(session)
    return {"templateId": None}
