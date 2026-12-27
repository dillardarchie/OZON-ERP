from __future__ import annotations

from typing import Any, Callable, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class TabContractModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class TabJobSpec(TabContractModel):
    url: str
    wait_for: str | None = Field(default=None, alias="waitFor")
    extract_script_id: str = Field(default="ozon_product", alias="extractScriptId")
    extract_args: dict[str, Any] = Field(default_factory=dict, alias="extractArgs")
    timeout_sec: float = Field(default=45, gt=0, le=900, alias="timeoutSec")
    require_logged_in: bool = Field(default=False, alias="requireLoggedIn")
    store_id: str | None = Field(default=None, alias="storeId")
    close_on_finish: bool = Field(default=True, alias="closeOnFinish")


class TabVerification(TabContractModel):
    need_human: bool = Field(default=True, alias="needHuman")
    reason: str = ""
    message: str = ""
    sku: str = ""
    tab_url: str | None = Field(default=None, alias="tabUrl")


class TabResult(TabContractModel):
    ok: bool
    status: Literal["success", "partial", "blocked", "failed", "error", "no_browser", "not_found"]
    data: dict[str, Any] | None = None
    error: str | None = None
    verification: TabVerification | None = None


OnTabState = Callable[[str, TabVerification | dict[str, Any] | None], None]


class BrowserTabPort(Protocol):
    def run_job(self, spec: TabJobSpec, on_state: OnTabState | None = None) -> TabResult:
        ...
