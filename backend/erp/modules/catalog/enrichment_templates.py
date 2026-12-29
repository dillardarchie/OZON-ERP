"""采集箱副内容（richContent）生成模板：内置模板 + 自定义模板持久化。

设计边界
--------
* 内置模板为代码常量（只读、不可删除/编辑，可复制为自定义模板），保证默认行为
  稳定且可测试；用户模板落 ``catalog_rich_templates``（迁移 0045）。
* 模板只描述生成策略：图文/纯文字、图片源、最多图片数（1–8）、布局
  （auto/chess/roll/text）、附加风格提示（仅风格补充，不覆盖 V03/俄语/安全约束）。
* 任务创建时解析并快照模板写入 job options；运行中模板被修改/删除仍按快照执行。
  创建时未知/非法模板 ID 返回 422；运行期快照缺失且模板不存在时回退默认模板，
  由调用方写入 notes。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .models import CatalogRichTemplate

DEFAULT_TEMPLATE_ID = "builtin_main_first"
MAX_TEMPLATE_IMAGES = 8
MIN_TEMPLATE_IMAGES = 1
MAX_PROMPT_HINT_CHARS = 300

KINDS = ("image_text", "text_only")
IMAGE_SOURCES = ("main", "detail", "all", "none")
LAYOUTS = ("auto", "chess", "roll", "text")

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,48}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "builtin_main_first",
        "name": "图文·主图优先",
        "kind": "image_text",
        "imageSource": "main",
        "maxImages": 4,
        "layout": "auto",
        "promptHint": "",
        "builtin": True,
        "sortOrder": 10,
        "description": "默认模板：商品主图优先，图文混排/拼图（对齐现有自动选图策略）",
    },
    {
        "id": "builtin_detail_first",
        "name": "图文·细节图优先",
        "kind": "image_text",
        "imageSource": "detail",
        "maxImages": 4,
        "layout": "auto",
        "promptHint": "",
        "builtin": True,
        "sortOrder": 20,
        "description": "优先使用细节图/详情图（detailImages），不足时回退主图并在说明中标注",
    },
    {
        "id": "builtin_all_images",
        "name": "图文·全部图片",
        "kind": "image_text",
        "imageSource": "all",
        "maxImages": 8,
        "layout": "auto",
        "promptHint": "",
        "builtin": True,
        "sortOrder": 30,
        "description": "主图+细节图综合，最多 8 张（较费视觉额度）",
    },
    {
        "id": "builtin_text_only",
        "name": "纯文字",
        "kind": "text_only",
        "imageSource": "none",
        "maxImages": 1,
        "layout": "text",
        "promptHint": "",
        "builtin": True,
        "sortOrder": 40,
        "description": "不取图、不调用 vision，仅用文本模型生成 raTextBlock 纯文字富内容；无图商品也可用",
    },
)

_BUILTIN_BY_ID = {row["id"]: row for row in BUILTIN_TEMPLATES}


class RichTemplateError(ValueError):
    """模板校验/查找错误（路由层映射为 HTTP 状态码）。"""

    def __init__(self, message: str, status_code: int = 422, code: str = "invalid_rich_template"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _public_builtin(row: dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    data["builtin"] = True
    data["editable"] = False
    data["deletable"] = False
    data["isDefault"] = data["id"] == DEFAULT_TEMPLATE_ID
    return data


def _row_to_dict(row: CatalogRichTemplate) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "kind": row.kind,
        "imageSource": row.image_source,
        "maxImages": int(row.max_images or MIN_TEMPLATE_IMAGES),
        "layout": row.layout or "auto",
        "promptHint": row.prompt_hint or "",
        "builtin": bool(row.is_builtin),
        "editable": not bool(row.is_builtin),
        "deletable": not bool(row.is_builtin),
        "sortOrder": int(row.sort_order or 100),
        "isDefault": False,
        "createdAt": row.created_at.isoformat() if row.created_at else "",
        "updatedAt": row.updated_at.isoformat() if row.updated_at else "",
    }


def _snapshot(data: dict[str, Any]) -> dict[str, Any]:
    """Stable template snapshot stored in job options (no timestamps/derived flags)."""
    return {
        "id": data["id"],
        "name": data["name"],
        "kind": data["kind"],
        "imageSource": data["imageSource"],
        "maxImages": int(data["maxImages"]),
        "layout": data["layout"],
        "promptHint": data["promptHint"],
        "builtin": bool(data.get("builtin", False)),
    }


def default_template() -> dict[str, Any]:
    return _public_builtin(_BUILTIN_BY_ID[DEFAULT_TEMPLATE_ID])


def default_snapshot() -> dict[str, Any]:
    return _snapshot(_BUILTIN_BY_ID[DEFAULT_TEMPLATE_ID])


def _validate_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise RichTemplateError("模板名称必须是字符串")
    name = raw.strip()
    if not name:
        raise RichTemplateError("请填写模板名称")
    if len(name) > 80:
        raise RichTemplateError("模板名称不能超过 80 个字符")
    if _CONTROL_CHARS.search(name) or "\n" in name or "\r" in name:
        raise RichTemplateError("模板名称不能包含换行或控制字符")
    return name


def _validate_prompt_hint(raw: Any) -> str:
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise RichTemplateError("附加风格提示必须是字符串")
    if _CONTROL_CHARS.search(raw):
        raise RichTemplateError("附加风格提示不能包含控制字符")
    hint = " ".join(raw.split())
    if len(hint) > MAX_PROMPT_HINT_CHARS:
        raise RichTemplateError(f"附加风格提示不能超过 {MAX_PROMPT_HINT_CHARS} 个字符")
    return hint


def _validate_max_images(raw: Any, *, default: int = 4) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise RichTemplateError("最多图片数必须是 1–8 的整数")
    if not MIN_TEMPLATE_IMAGES <= raw <= MAX_TEMPLATE_IMAGES:
        raise RichTemplateError("最多图片数必须在 1–8 之间")
    return raw


def _validate_fields(payload: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RichTemplateError("模板请求体必须是 JSON 对象")
    base = existing or {}
    raw_name = payload.get("name", base.get("name"))
    name = _validate_name(raw_name)

    raw_kind = payload.get("kind", base.get("kind"))
    if not isinstance(raw_kind, str) or raw_kind.strip() not in KINDS:
        raise RichTemplateError("模板类型必须是 image_text（图文）或 text_only（纯文字）")
    kind = raw_kind.strip()

    raw_source = payload.get("imageSource", base.get("imageSource"))
    if raw_source is None:
        raw_source = "none" if kind == "text_only" else "main"
    if not isinstance(raw_source, str) or raw_source.strip() not in IMAGE_SOURCES:
        raise RichTemplateError("图片来源必须是 main/detail/all/none 之一")
    source = raw_source.strip()

    raw_layout = payload.get("layout", base.get("layout"))
    if raw_layout is None:
        raw_layout = "text" if kind == "text_only" else "auto"
    if not isinstance(raw_layout, str) or raw_layout.strip() not in LAYOUTS:
        raise RichTemplateError("布局必须是 auto/chess/roll/text 之一")
    layout = raw_layout.strip()

    raw_max = payload.get("maxImages", base.get("maxImages"))
    if kind == "text_only":
        if source != "none":
            raise RichTemplateError("纯文字模板不取图，图片来源必须为 none")
        if layout not in ("auto", "text"):
            raise RichTemplateError("纯文字模板不支持图文布局（布局需为 auto 或 text）")
        layout = "text"
        max_images = _validate_max_images(raw_max, default=1)
        if max_images != 1:
            raise RichTemplateError("纯文字模板不使用图片，最多图片数必须为 1")
    else:
        if source == "none":
            raise RichTemplateError("图文模板需要选择图片来源（main/detail/all）")
        if layout == "text":
            raise RichTemplateError("图文模板不支持纯文字布局，请选择 auto/chess/roll")
        max_images = _validate_max_images(raw_max, default=4)

    prompt_hint = _validate_prompt_hint(payload.get("promptHint", base.get("promptHint")))
    raw_sort = payload.get("sortOrder", base.get("sortOrder"))
    if raw_sort is None:
        sort_order = 100
    elif isinstance(raw_sort, bool) or not isinstance(raw_sort, int) or not 0 <= raw_sort <= 9999:
        raise RichTemplateError("排序值必须是 0–9999 的整数")
    else:
        sort_order = raw_sort
    return {
        "name": name,
        "kind": kind,
        "imageSource": source,
        "maxImages": max_images,
        "layout": layout,
        "promptHint": prompt_hint,
        "sortOrder": sort_order,
    }


def normalize_snapshot(raw: Any) -> dict[str, Any] | None:
    """Validate a template snapshot read back from job options; None when invalid/absent."""
    if not isinstance(raw, dict):
        return None
    template_id = raw.get("id")
    if not isinstance(template_id, str) or not _ID_PATTERN.match(template_id.strip()):
        return None
    try:
        fields = _validate_fields(raw, existing=None)
    except RichTemplateError:
        return None
    snapshot = _snapshot({
        "id": template_id.strip(),
        **fields,
        "builtin": bool(raw.get("builtin", False)),
    })
    return snapshot


def _custom_templates(session: Session) -> list[CatalogRichTemplate]:
    return list(
        session.scalars(
            select(CatalogRichTemplate).order_by(
                CatalogRichTemplate.sort_order,
                CatalogRichTemplate.created_at,
                CatalogRichTemplate.name,
            )
        )
    )


def list_templates(session: Session) -> list[dict[str, Any]]:
    rows = [_public_builtin(row) for row in BUILTIN_TEMPLATES]
    rows.extend(_row_to_dict(row) for row in _custom_templates(session))
    return rows


def _find_template(session: Session, template_id: Any) -> dict[str, Any] | None:
    if not isinstance(template_id, str):
        return None
    key = template_id.strip()
    if not key:
        return None
    builtin = _BUILTIN_BY_ID.get(key)
    if builtin is not None:
        return _public_builtin(builtin)
    row = session.get(CatalogRichTemplate, key)
    if row is None:
        return None
    return _row_to_dict(row)


def get_template(session: Session, template_id: str) -> dict[str, Any]:
    template = _find_template(session, template_id)
    if template is None:
        raise RichTemplateError("模板不存在", status_code=404, code="template_not_found")
    return template


def _duplicate_name(session: Session, name: str, *, exclude_id: str | None = None) -> bool:
    if any(str(row["name"]) == name for row in BUILTIN_TEMPLATES):
        return True
    for row in _custom_templates(session):
        if row.id == exclude_id:
            continue
        if row.name == name:
            return True
    return False


def create_template(session: Session, payload: dict[str, Any]) -> dict[str, Any]:
    fields = _validate_fields(payload)
    if _duplicate_name(session, fields["name"]):
        raise RichTemplateError("同名模板已存在，请更换名称", status_code=400, code="duplicate_template_name")
    template_id = f"tpl_{uuid.uuid4().hex[:12]}"
    now = datetime.now()
    row = CatalogRichTemplate(
        id=template_id,
        name=fields["name"],
        kind=fields["kind"],
        image_source=fields["imageSource"],
        max_images=fields["maxImages"],
        layout=fields["layout"],
        prompt_hint=fields["promptHint"],
        is_builtin=False,
        sort_order=fields["sortOrder"],
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return _row_to_dict(row)


def update_template(session: Session, template_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    if isinstance(template_id, str) and template_id.strip() in _BUILTIN_BY_ID:
        raise RichTemplateError(
            "内置模板不可编辑，可复制为自定义模板后修改", status_code=400, code="builtin_template_immutable"
        )
    row = session.get(CatalogRichTemplate, str(template_id or "").strip())
    if row is None:
        raise RichTemplateError("模板不存在", status_code=404, code="template_not_found")
    existing = {
        "name": row.name,
        "kind": row.kind,
        "imageSource": row.image_source,
        "maxImages": row.max_images,
        "layout": row.layout,
        "promptHint": row.prompt_hint,
        "sortOrder": row.sort_order,
    }
    fields = _validate_fields(payload, existing=existing)
    if _duplicate_name(session, fields["name"], exclude_id=row.id):
        raise RichTemplateError("同名模板已存在，请更换名称", status_code=400, code="duplicate_template_name")
    row.name = fields["name"]
    row.kind = fields["kind"]
    row.image_source = fields["imageSource"]
    row.max_images = fields["maxImages"]
    row.layout = fields["layout"]
    row.prompt_hint = fields["promptHint"]
    row.sort_order = fields["sortOrder"]
    row.updated_at = datetime.now()
    session.add(row)
    session.commit()
    session.refresh(row)
    return _row_to_dict(row)


def delete_template(session: Session, template_id: str) -> None:
    key = str(template_id or "").strip()
    if key in _BUILTIN_BY_ID:
        raise RichTemplateError(
            "内置模板不可删除，可恢复默认或复制为自定义模板", status_code=400, code="builtin_template_immutable"
        )
    row = session.get(CatalogRichTemplate, key)
    if row is None:
        raise RichTemplateError("模板不存在", status_code=404, code="template_not_found")
    session.delete(row)
    session.commit()


def reset_templates(session: Session) -> list[dict[str, Any]]:
    """删除全部自定义模板，恢复为内置默认模板集合。"""
    session.execute(delete(CatalogRichTemplate))
    session.commit()
    return list_templates(session)


def snapshot_for_job(session: Session, rich_template_id: Any) -> dict[str, Any]:
    """Resolve a template ID at job creation time; unknown/invalid ID raises 422."""
    if rich_template_id is None or (isinstance(rich_template_id, str) and not rich_template_id.strip()):
        return default_snapshot()
    if not isinstance(rich_template_id, str) or not _ID_PATTERN.match(rich_template_id.strip()):
        raise RichTemplateError(
            "副内容模板 ID 非法", status_code=422, code="invalid_rich_template"
        )
    key = rich_template_id.strip()
    template = _find_template(session, key)
    if template is None:
        raise RichTemplateError(
            f"未知的副内容模板：{key}", status_code=422, code="rich_template_not_found"
        )
    return _snapshot(template)


def resolve_for_options(session: Session, options: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
    """Resolve the template snapshot used during job execution.

    Prefers the snapshot stored at job creation (immune to later edits/deletes).
    Falls back to DB lookup for legacy jobs without a snapshot; if that template
    is gone/invalid, falls back to the default template and returns a note.
    """
    opts = options if isinstance(options, dict) else {}
    raw_snapshot = opts.get("richTemplate")
    snapshot = normalize_snapshot(raw_snapshot)
    if snapshot is not None:
        return snapshot, ""
    raw_id = opts.get("richTemplateId")
    if raw_id not in (None, "") and str(raw_id).strip():
        key = str(raw_id).strip()
        try:
            if not _ID_PATTERN.match(key):
                raise RichTemplateError("副内容模板 ID 非法", status_code=422, code="invalid_rich_template")
            template = _find_template(session, key)
            if template is None:
                raise RichTemplateError(f"未知的副内容模板：{key}", status_code=422, code="rich_template_not_found")
            return _snapshot(template), ""
        except RichTemplateError:
            default = default_snapshot()
            return default, (
                f"副内容模板不存在、已删除或无效（{key[:48]}），已回退默认模板「{default['name']}」"
            )
    if raw_snapshot not in (None, "", {}):
        default = default_snapshot()
        return default, f"副内容模板快照无效，已回退默认模板「{default['name']}」"
    return default_snapshot(), ""


__all__ = [
    "BUILTIN_TEMPLATES",
    "DEFAULT_TEMPLATE_ID",
    "MAX_PROMPT_HINT_CHARS",
    "MAX_TEMPLATE_IMAGES",
    "MIN_TEMPLATE_IMAGES",
    "RichTemplateError",
    "create_template",
    "default_snapshot",
    "default_template",
    "delete_template",
    "get_template",
    "list_templates",
    "normalize_snapshot",
    "reset_templates",
    "resolve_for_options",
    "snapshot_for_job",
    "update_template",
]
