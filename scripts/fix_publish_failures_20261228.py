"""修复 2026-12-28 两个上架失败商品的数据（默认 dry-run 只读，显式 --apply 才写库）。

目标与边界（只改下列两个商品的指定字段，不重试发布、不改其他字段）：

1. ``id_bdd0372143``（Ozon 7515624550，BR_hashtag_marketing）
   - 使用 ``erp.modules.catalog.tags`` 的新营销词过滤规则清洗 ``extra.hashtags`` /
     ``extra.tags``；
   - 用 ``format_ozon_hashtags`` 重新生成 ``attributes[23171]``；
   - 日志/输出保留原始 hashtags、原始 tags 与原始 23171 属性，便于审计。

2. ``id_2afd2af7cd``（Ozon 7515622772，ERROR_ATTRIBUTE_IS_NOT_COLLECTION，属性 85）
   - ``attributes`` 中 id=85 只保留一条 ``Нет бренда``（dictionary_value_id
     126745801，value/sourceValue 一致），删除重复 85；
   - 去重 4383 / 6383 / 8415 三个重复属性（同 id 合并，多值属性保留唯一值并去重）；
   - ``extra.characteristics`` 中 ``Бренд`` 的值改为 ``Нет бренда``（与商品 brand
     ``无品牌`` 口径一致）；
   - 顶层 ``brand`` 不改。

用法（请使用主仓 ``backend/.env``；默认 dry-run 使用只读事务，不写库）::

    python scripts/fix_publish_failures_20261228.py --env-file /path/to/backend/.env
    python scripts/fix_publish_failures_20261228.py --env-file /path/to/backend/.env --apply

注意：本脚本不修改 ``publish_tasks`` / ``publish_records`` / 商品状态，也不调用 Ozon。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from erp.modules.catalog import tags as catalog_tags  # noqa: E402

PRODUCT_HASHTAGS_ID = "id_bdd0372143"
PRODUCT_ATTRIBUTES_ID = "id_2afd2af7cd"
TARGET_PRODUCT_IDS = (PRODUCT_HASHTAGS_ID, PRODUCT_ATTRIBUTES_ID)

OZON_PRODUCT_IDS = {
    PRODUCT_HASHTAGS_ID: "7515624550",
    PRODUCT_ATTRIBUTES_ID: "7515622772",
}
TARGET_NO_BRAND_VALUE = "Нет бренда"
TARGET_NO_BRAND_DICTIONARY_ID = 126745801
DUPLICATE_ATTR_IDS_TO_DEDUPE = (4383, 6383, 8415)


def _strip_tag_entry(item: Any) -> str:
    if isinstance(item, dict):
        item = item.get("value") or item.get("name") or item.get("text") or ""
    text = str(item or "").strip().lstrip("#").strip()
    return " ".join(text.split())


def _extra_layers(extra: dict[str, Any]) -> list[dict[str, Any]]:
    """返回 extra 顶层以及历史嵌套 extra（若存在）供同字段镜像清洗。"""
    layers = [extra]
    nested = extra.get("extra")
    if isinstance(nested, dict):
        layers.append(nested)
    return layers


def _clean_extra_tags(extra: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """清洗 extra（及历史嵌套 extra）中的 hashtags/tags，并返回审计信息。"""
    new_extra = copy.deepcopy(extra) if isinstance(extra, dict) else {}
    layers = _extra_layers(new_extra)
    top = layers[0]
    raw_hashtags = copy.deepcopy(top.get("hashtags"))
    raw_tags = copy.deepcopy(top.get("tags"))

    hashtags_present = raw_hashtags not in (None, "", [])
    if hashtags_present:
        cleaned = catalog_tags.normalize_tags(raw_hashtags)
    else:
        cleaned = catalog_tags.normalize_tags(raw_tags)

    # 其它层（嵌套镜像）若各自有值，也按同一规则清洗；最终与顶层业务真源对齐。
    nested_before = None
    if len(layers) > 1:
        nested = layers[1]
        nested_before = {
            "hashtags": copy.deepcopy(nested.get("hashtags")),
            "tags": copy.deepcopy(nested.get("tags")),
        }

    for layer in layers:
        if "hashtags" in layer or layer is top:
            layer["hashtags"] = list(cleaned)
        if "tags" in layer or layer is top:
            layer["tags"] = list(cleaned)

    original_entries: list[str] = []
    for raw in (raw_hashtags, raw_tags):
        if isinstance(raw, (list, tuple, set)):
            original_entries.extend(_strip_tag_entry(item) for item in raw)
        elif isinstance(raw, str):
            original_entries.extend(
                _strip_tag_entry(part) for part in raw.replace(";", ",").split(",")
            )
    cleaned_set = set(cleaned)
    removed_tags: list[str] = []
    for entry in original_entries:
        if entry and entry not in cleaned_set and entry not in removed_tags:
            removed_tags.append(entry)

    marketing_terms: list[str] = []
    for term in catalog_tags.find_marketing_terms(raw_hashtags) + catalog_tags.find_marketing_terms(raw_tags):
        if term.lower() not in {existing.lower() for existing in marketing_terms}:
            marketing_terms.append(term)

    audit = {
        "originalHashtags": raw_hashtags,
        "originalTags": raw_tags,
        "nestedExtraBefore": nested_before,
        "cleanedTags": cleaned,
        "removedTags": removed_tags,
        "marketingTermsFound": marketing_terms,
    }
    return new_extra, audit


def build_tag_product_fix(product: dict[str, Any]) -> dict[str, Any]:
    """纯函数：生成 hashtags 商品的目标 attributes/extra 及前后对比（不修改入参）。"""
    original_attrs = copy.deepcopy(product.get("attributes") or [])
    if not isinstance(original_attrs, list):
        original_attrs = []
    original_extra = copy.deepcopy(product.get("extra") or {})
    if not isinstance(original_extra, dict):
        original_extra = {}

    new_extra, tag_audit = _clean_extra_tags(original_extra)
    cleaned_tags = tag_audit["cleanedTags"]
    new_tag_attr = catalog_tags.ozon_hashtag_attribute(cleaned_tags)

    first_tag_index = next(
        (index for index, attr in enumerate(original_attrs) if catalog_tags.is_tag_attribute(attr)),
        None,
    )
    remaining = [attr for attr in original_attrs if not catalog_tags.is_tag_attribute(attr)]
    if new_tag_attr is not None:
        if first_tag_index is None:
            remaining.append(new_tag_attr)
        else:
            remaining.insert(min(first_tag_index, len(remaining)), new_tag_attr)
    new_attrs = remaining

    original_tag_attrs = [
        copy.deepcopy(attr) for attr in original_attrs if catalog_tags.is_tag_attribute(attr)
    ]
    changed = new_attrs != original_attrs or new_extra != original_extra
    audit = {
        "productId": product.get("id"),
        "ozonProductId": product.get("ozon_product_id") or product.get("ozonProductId")
        or OZON_PRODUCT_IDS.get(str(product.get("id") or "")),
        "changed": changed,
        **tag_audit,
        "originalTagAttribute": original_tag_attrs,
        "newTagAttribute": copy.deepcopy(new_tag_attr),
        "before": {
            "attributesCount": len(original_attrs),
            "tagAttributeCount": len(original_tag_attrs),
            "hashtagCount": len(tag_audit["originalHashtags"] or [])
            if isinstance(tag_audit["originalHashtags"], (list, tuple)) else None,
            "tagsCount": len(tag_audit["originalTags"] or [])
            if isinstance(tag_audit["originalTags"], (list, tuple)) else None,
        },
        "after": {
            "attributesCount": len(new_attrs),
            "tagAttributeCount": 1 if new_tag_attr is not None else 0,
            "hashtagCount": len(cleaned_tags),
            "tagsCount": len(cleaned_tags),
        },
    }
    return {"attributes": new_attrs, "extra": new_extra, "details": audit}


def _value_signature(value: Any) -> tuple:
    if isinstance(value, dict):
        if value.get("dictionary_value_id") not in (None, "", 0, "0"):
            return ("dict", str(value.get("dictionary_value_id")))
        if value.get("value") not in (None, ""):
            return ("value", str(value.get("value")))
        return ("json", json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
    return ("scalar", str(value))


def _merge_duplicate_target_attribute(entries: list[dict[str, Any]]) -> dict[str, Any]:
    first = copy.deepcopy(entries[0])
    merged_values: list[Any] = []
    seen: set[tuple] = set()
    for entry in entries:
        values = entry.get("values") if isinstance(entry.get("values"), list) else []
        if not values:
            if entry.get("dictionary_value_id") not in (None, "", 0, "0"):
                values = [{"dictionary_value_id": entry.get("dictionary_value_id")}]
            elif entry.get("value") not in (None, ""):
                values = [{"value": str(entry.get("value"))}]
        for value in values:
            signature = _value_signature(value)
            if signature in seen:
                continue
            seen.add(signature)
            merged_values.append(copy.deepcopy(value))
    if merged_values:
        first["values"] = merged_values
        dict_ids: list[Any] = []
        for value in merged_values:
            if isinstance(value, dict) and value.get("dictionary_value_id") not in (None, "", 0, "0"):
                vid = value.get("dictionary_value_id")
                if vid not in dict_ids:
                    dict_ids.append(vid)
        if dict_ids:
            if len(dict_ids) == 1:
                if isinstance(first.get("dictionary_value_ids"), list):
                    first["dictionary_value_ids"] = dict_ids
                else:
                    first["dictionary_value_id"] = dict_ids[0]
                    first.pop("dictionary_value_ids", None)
            else:
                first["dictionary_value_ids"] = dict_ids
                first.pop("dictionary_value_id", None)
    return first


def _canonical_brand_attr(existing: dict[str, Any]) -> dict[str, Any]:
    canonical = copy.deepcopy(existing)
    canonical["id"] = 85
    canonical["name"] = existing.get("name") or "Бренд"
    canonical["value"] = TARGET_NO_BRAND_VALUE
    canonical["sourceValue"] = TARGET_NO_BRAND_VALUE
    canonical["values"] = [{"dictionary_value_id": TARGET_NO_BRAND_DICTIONARY_ID}]
    canonical["dictionary_value_id"] = TARGET_NO_BRAND_DICTIONARY_ID
    canonical.pop("dictionary_value_ids", None)
    return canonical


def _is_brand_characteristic_title(title: Any) -> bool:
    text = str(title or "").strip().lower()
    return text in {"бренд", "brand", "品牌"}


def build_attribute_product_fix(product: dict[str, Any]) -> dict[str, Any]:
    """纯函数：生成属性 85/重复属性/extra.characteristics 修复结果（不修改入参）。"""
    original_attrs = copy.deepcopy(product.get("attributes") or [])
    if not isinstance(original_attrs, list):
        original_attrs = []
    original_extra = copy.deepcopy(product.get("extra") or {})
    if not isinstance(original_extra, dict):
        original_extra = {}

    target_ids = {85, *DUPLICATE_ATTR_IDS_TO_DEDUPE}
    grouped: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    for index, attr in enumerate(original_attrs):
        if not isinstance(attr, dict):
            continue
        try:
            aid = int(attr.get("id"))
        except (TypeError, ValueError):
            continue
        if aid in target_ids:
            grouped.setdefault(aid, []).append((index, attr))

    first_index_by_id = {
        aid: min(index for index, _ in entries) for aid, entries in grouped.items()
    }
    replacement_by_index: dict[int, dict[str, Any]] = {}
    skip_indexes: set[int] = set()
    for aid, entries in grouped.items():
        first_index = first_index_by_id[aid]
        if aid == 85:
            replacement_by_index[first_index] = _canonical_brand_attr(entries[0][1])
        else:
            replacement_by_index[first_index] = _merge_duplicate_target_attribute(
                [entry for _, entry in entries]
            )
        for index, _ in entries:
            if index != first_index:
                skip_indexes.add(index)

    new_attrs: list[dict[str, Any]] = []
    for index, attr in enumerate(original_attrs):
        if index in skip_indexes:
            continue
        if index in replacement_by_index:
            new_attrs.append(replacement_by_index[index])
        else:
            new_attrs.append(copy.deepcopy(attr))

    new_extra = copy.deepcopy(original_extra)
    characteristics_before: list[dict[str, Any]] = []
    characteristics_after: list[dict[str, Any]] = []
    for layer in _extra_layers(new_extra):
        characteristics = layer.get("characteristics")
        if not isinstance(characteristics, list):
            continue
        for entry in characteristics:
            if not isinstance(entry, dict) or not _is_brand_characteristic_title(entry.get("title")):
                continue
            characteristics_before.append(copy.deepcopy(entry))
            entry["value"] = TARGET_NO_BRAND_VALUE
            characteristics_after.append(copy.deepcopy(entry))

    def _selected(attrs: list[Any]) -> list[Any]:
        selected = []
        for attr in attrs:
            if not isinstance(attr, dict):
                continue
            try:
                aid = int(attr.get("id"))
            except (TypeError, ValueError):
                continue
            if aid in target_ids:
                selected.append(copy.deepcopy(attr))
        return selected

    changed = new_attrs != original_attrs or new_extra != original_extra
    before_selected = _selected(original_attrs)
    after_selected = _selected(new_attrs)
    audit = {
        "productId": product.get("id"),
        "ozonProductId": product.get("ozon_product_id") or product.get("ozonProductId")
        or OZON_PRODUCT_IDS.get(str(product.get("id") or "")),
        "changed": changed,
        "originalBrand": product.get("brand"),
        "newBrand": product.get("brand"),
        "before": {
            "attributesCount": len(original_attrs),
            "attributeCounts": {
                str(aid): len(entries) for aid, entries in sorted(grouped.items())
            },
            "targetAttributes": before_selected,
            "characteristicsBrand": characteristics_before,
        },
        "after": {
            "attributesCount": len(new_attrs),
            "attributeCounts": {
                str(aid): sum(
                    1 for attr in new_attrs
                    if isinstance(attr, dict) and str(attr.get("id")) == str(aid)
                )
                for aid in sorted(target_ids)
            },
            "targetAttributes": after_selected,
            "characteristicsBrand": characteristics_after,
        },
    }
    return {"attributes": new_attrs, "extra": new_extra, "details": audit}


def run_fix(session, *, dry_run: bool = True, product_ids: tuple[str, ...] | None = None) -> dict[str, Any]:
    """对给定 Session 执行/预览两个商品的数据修复。

    dry_run=True 时只读（PostgreSQL 额外开启只读事务），绝不修改 ORM 对象或提交；
    返回结构化摘要（含原始值/前后对比），可直接打印为脚本日志。
    """
    from sqlalchemy import select, text

    from erp.modules.catalog.models import Product

    ids = tuple(product_ids or TARGET_PRODUCT_IDS)
    if dry_run and session.bind is not None and session.bind.dialect.name == "postgresql":
        session.execute(text("SET TRANSACTION READ ONLY"))

    rows = {
        row.id: row
        for row in session.scalars(select(Product).where(Product.id.in_(ids))).all()
    }
    results: list[dict[str, Any]] = []
    missing: list[str] = []
    for product_id in ids:
        row = rows.get(product_id)
        if row is None:
            missing.append(product_id)
            results.append({
                "productId": product_id,
                "ozonProductId": OZON_PRODUCT_IDS.get(product_id),
                "changed": False,
                "applied": False,
                "missing": True,
            })
            continue
        snapshot = {
            "id": row.id,
            "brand": row.brand,
            "ozon_product_id": row.ozon_product_id,
            "attributes": copy.deepcopy(row.attributes or []),
            "extra": copy.deepcopy(row.extra or {}),
        }
        if product_id == PRODUCT_HASHTAGS_ID:
            plan = build_tag_product_fix(snapshot)
        else:
            plan = build_attribute_product_fix(snapshot)
        details = plan["details"]
        result = {
            **details,
            "applied": False,
            "missing": False,
        }
        if not dry_run and details["changed"]:
            old_updated_at = row.updated_at
            # 只回写目标字段；updated_at 保持原值，避免修改“其它字段”。
            row.attributes = plan["attributes"]
            row.extra = plan["extra"]
            row.updated_at = old_updated_at
            result["applied"] = True
        results.append(result)

    if not dry_run:
        session.flush()
    return {
        "mode": "dry-run" if dry_run else "apply",
        "dryRun": bool(dry_run),
        "targetProductIds": list(ids),
        "missingProductIds": missing,
        "products": results,
    }


def _load_env_file(env_file: Path) -> int:
    if not env_file.is_file():
        raise FileNotFoundError(f"找不到环境文件: {env_file}")
    loaded = 0
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            os.environ[key] = value
            loaded += 1
    return loaded


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001 - 非标准流时保持原编码
                pass
    parser = argparse.ArgumentParser(
        description="修复 2026-12-28 两个 Ozon 上架失败商品的数据（默认只读 dry-run）"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="只读预览（默认）")
    mode_group.add_argument("--apply", action="store_true", help="显式写入数据库（危险操作）")
    parser.add_argument(
        "--env-file",
        default=os.getenv("GEEKOZON_ENV_FILE") or str(_BACKEND_DIR / ".env"),
        help="数据库环境文件（默认 backend/.env；worktree 运行可指向主仓 backend/.env）",
    )
    args = parser.parse_args(argv)
    dry_run = not args.apply

    env_file = Path(args.env_file)
    loaded = _load_env_file(env_file)
    print(f"[fix_publish_failures] env_file={env_file} loaded={loaded}", file=sys.stderr)
    if not os.getenv("GEEKOZON_DATABASE_URL"):
        print("[fix_publish_failures] 缺少 GEEKOZON_DATABASE_URL", file=sys.stderr)
        return 2

    from erp.core.database import session_factory

    session = session_factory()()
    try:
        summary = run_fix(session, dry_run=dry_run)
        if dry_run:
            session.rollback()
        else:
            session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))
    return 0 if not summary["missingProductIds"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
