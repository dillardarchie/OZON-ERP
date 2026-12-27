from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StrictBool, field_validator

Status = Literal[
    "ALL", "IN_SALE", "TO_SUPPLY", "VALIDATION_STATE_FAIL", "PARTIAL_APPROVED",
    "REMOVED_FROM_SALE", "ARCHIVED", "MANUAL_ARCHIVED",
]
Scope = Literal["selected", "all"]
Choice = Literal["0", "1", "2"]
Ids = Annotated[list[PositiveInt], Field(min_length=1, max_length=10000)]
Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Pagination(StrictModel):
    page: PositiveInt = 1
    pageSize: int = Field(10, ge=1, le=5000)


class ProductQuery(Pagination):
    shopId: PositiveInt | None = None
    offerId: str | None = None
    skus: str | None = None
    name: str | None = None
    patrolStatus: Choice | None = None
    patrolStaos: Choice | None = None
    pas: Choice | None = None
    careStatus: Literal["0", "1"] | None = None
    status: Status | None = "ALL"
    sortBy: Literal["patrolMin", "patrolMax"] | None = None
    sortDir: Literal["asc", "desc"] | None = None
    lastId: int | None = None

    @field_validator("*", mode="before")
    @classmethod
    def empty_filter(cls, value):
        return None if value == "" else value


class Care(StrictModel):
    careStatus: Literal["0", "1"]


class BatchCare(Care):
    ids: Ids


class PriceInfo(StrictModel):
    shopId: PositiveInt
    offerId: str = Field(min_length=1)


class Confirmation(StrictModel):
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def require_confirmation(cls, value):
        if not value:
            raise ValueError("请先确认操作")
        return value


class Write(Confirmation):
    idempotencyKey: str | None = Field(default=None, min_length=1, max_length=128)


class Price(Write):
    price: Money = Field(gt=0)
    oldPrice: Money | None = None
    minPrice: Money | None = None
    currencyCode: str = Field(pattern="^[A-Z]{3}$")

    @field_validator("oldPrice", "minPrice", mode="before")
    @classmethod
    def blank_optional_price(cls, value):
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("price", mode="before")
    @classmethod
    def require_price(cls, value):
        if isinstance(value, str) and not value.strip():
            raise ValueError("请输入售价")
        return value

    @field_validator("currencyCode", mode="before")
    @classmethod
    def normalize_currency(cls, value):
        if value is None:
            return value
        return str(value).strip().upper()


class Export(StrictModel):
    scope: Scope
    ids: Ids | None = None
    query: ProductQuery | None = None
    format: Literal["csv", "xlsx"] = "csv"


class Run(StrictModel):
    scope: Scope
    productIds: Ids | None = None
    driver: Literal["browser_tab"] = "browser_tab"
    shopId: PositiveInt | None = None


class Load(StrictModel):
    shopIds: Ids
    filter: Status = "ALL"


class KickAdd(StrictModel):
    productIds: Ids


class KickIds(StrictModel):
    ids: Ids


class KickDelete(KickIds, Confirmation):
    pass


class KickConfig(StrictModel):
    cond1: bool = False
    cond2: bool = True
    cond3: bool = True
    appeal: Literal["notMine", "price"] = "notMine"
    text: str = Field(default="", max_length=10000)
    psd: bool = True


class KickConfigBody(Confirmation):
    config: KickConfig


class Execute(KickIds, Write):
    config: KickConfig
