"""采集箱商品「属性状态」只读评估（已补全 / 待补充 / 需处理）。

判定标准完全由同目录 ``attribute_status_rules.json`` 配置驱动（规则文件可热更新，
修改后下次请求即生效）；本模块只做只读派生，不修改商品、不写数据库、不访问外网：

1. 先用配置的轻量阻断条件（类目匹配、标题、图片、详情字段）拦截明显不能发布的商品；
2. 在商品副本上执行与发布链路相同的属性映射（``publish.payload.map_product_attributes``）
   与 item 组装（``build_ozon_product_item``），用本地类目库校验类目必填属性与发布校验；
3. 用配置的标准属性槽位（``standard_slots``）检查「全量信息/标准要求的属性是否已进入
   attributes」，并汇总映射诊断里的未映射/字典未匹配项；
4. 有阻断 → ``action``（需处理）；否则有 gap → ``supplement``（待补充）；否则 ``complete``（已补全）。

类目 schema 仅读本地 ``category.service``（``LocalCategorySchema`` 覆盖了
``CategorySchema`` 的远程回退入口），按 ``(descriptionCategoryId, typeId)`` 缓存并可在
同一评估器内跨商品复用；本地缺 schema/字典时安全降级不抛异常，也不回退 Ozon 接口。
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from ..category import service as category_service
from ..publish import payload as payload_assembly

DEFAULT_RULES_PATH = Path(__file__).with_name("attribute_status_rules.json")

_STATUS_CODES = ("complete", "supplement", "action")
_SUPPORTED_BLOCKER_TYPES = {
    "category",
    "required_text",
    "min_list_items",
    "any_non_empty",
    "required_attributes",
    "publish_validation",
}
_SUPPORTED_TRIGGER_TYPES = {
    "always",
    "characteristic_aliases",
    "characteristic_quantity_suffix",
    "any_of",
    "all_of",
}

_RULES_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


class AttributeStatusRulesError(ValueError):
    """属性状态规则文件缺失/格式无效。"""


# ============================================================================
# 规则加载与校验
# ============================================================================


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise AttributeStatusRulesError(message)


def _validate_trigger(trigger: Any, where: str) -> None:
    _require(isinstance(trigger, dict), f"{where} 必须是对象")
    ttype = trigger.get("type")
    _require(
        isinstance(ttype, str) and ttype in _SUPPORTED_TRIGGER_TYPES,
        f"{where}.type 不受支持: {ttype!r}（支持 {sorted(_SUPPORTED_TRIGGER_TYPES)}）",
    )
    if ttype in ("characteristic_aliases", "characteristic_quantity_suffix"):
        aliases = trigger.get("aliases")
        _require(
            isinstance(aliases, list)
            and bool(aliases)
            and all(isinstance(alias, str) and alias.strip() for alias in aliases),
            f"{where}.aliases 必须是非空字符串数组",
        )
    elif ttype in ("any_of", "all_of"):
        conditions = trigger.get("conditions")
        _require(
            isinstance(conditions, list) and bool(conditions),
            f"{where}.conditions 必须是非空数组",
        )
        for index, condition in enumerate(conditions):
            _validate_trigger(condition, f"{where}.conditions[{index}]")


def validate_attribute_status_rules(rules: Any) -> None:
    """校验规则文件结构；非法配置抛出 ``AttributeStatusRulesError``。"""
    _require(isinstance(rules, dict), "规则根节点必须是对象")

    version = rules.get("version")
    _require(
        isinstance(version, int) and not isinstance(version, bool) and version >= 1,
        "version 必须是正整数",
    )

    statuses = rules.get("statuses")
    _require(isinstance(statuses, dict), "statuses 必须是对象")
    for code in _STATUS_CODES:
        entry = statuses.get(code)
        _require(
            isinstance(entry, dict) and bool(str(entry.get("label") or "").strip()),
            f"statuses.{code} 必须包含非空 label",
        )

    evaluation = rules.get("evaluation", {})
    _require(isinstance(evaluation, dict), "evaluation 必须是对象")
    if "priority" in evaluation:
        priority = evaluation.get("priority")
        _require(
            isinstance(priority, list) and set(priority) == set(_STATUS_CODES),
            f"evaluation.priority 必须恰好包含 {list(_STATUS_CODES)}",
        )
    mapping = evaluation.get("mapping", {})
    _require(isinstance(mapping, dict), "evaluation.mapping 必须是对象")

    reason_templates = rules.get("reasonTemplates", {})
    _require(isinstance(reason_templates, dict), "reasonTemplates 必须是对象")

    blockers = rules.get("blockers")
    _require(isinstance(blockers, list) and bool(blockers), "blockers 必须是非空数组")
    seen_blockers: set[str] = set()
    for index, blocker in enumerate(blockers):
        _require(isinstance(blocker, dict), f"blockers[{index}] 必须是对象")
        key = str(blocker.get("key") or "").strip()
        _require(bool(key), f"blockers[{index}] 缺少 key")
        _require(key not in seen_blockers, f"blockers key 重复: {key}")
        seen_blockers.add(key)

        btype = blocker.get("type")
        _require(
            isinstance(btype, str) and btype in _SUPPORTED_BLOCKER_TYPES,
            f"blockers[{key}] 不支持的 type: {btype!r}（支持 {sorted(_SUPPORTED_BLOCKER_TYPES)}）",
        )
        if btype in ("required_text", "any_non_empty"):
            fields = blocker.get("fields")
            _require(
                isinstance(fields, list)
                and bool(fields)
                and all(isinstance(field, str) and field.strip() for field in fields),
                f"blockers[{key}].fields 必须是非空字符串数组",
            )
        elif btype == "min_list_items":
            _require(
                isinstance(blocker.get("field"), str) and bool(blocker["field"].strip()),
                f"blockers[{key}].field 必填",
            )
            min_count = blocker.get("minCount", 1)
            _require(
                isinstance(min_count, int) and not isinstance(min_count, bool) and min_count >= 0,
                f"blockers[{key}].minCount 必须是非负整数",
            )
        elif btype == "category":
            fields = blocker.get("categoryIdFields")
            _require(
                isinstance(fields, list)
                and bool(fields)
                and all(isinstance(field, str) and field.strip() for field in fields),
                f"blockers[{key}].categoryIdFields 必须是非空字符串数组",
            )
            for reason_key in ("missingCategoryIdsReason", "categoryMatchFalseReason"):
                _require(
                    isinstance(blocker.get(reason_key), str)
                    and bool(blocker[reason_key].strip()),
                    f"blockers[{key}].{reason_key} 必填",
                )
        if btype in ("required_text", "min_list_items", "any_non_empty"):
            _require(
                isinstance(blocker.get("reason"), str) and bool(blocker["reason"].strip()),
                f"blockers[{key}].reason 必填",
            )
        elif btype in ("required_attributes", "publish_validation"):
            _require(
                isinstance(blocker.get("reasonPrefix"), str)
                and bool(blocker["reasonPrefix"].strip()),
                f"blockers[{key}].reasonPrefix 必填",
            )
        if "ignoreAttributeIds" in blocker:
            ids = blocker.get("ignoreAttributeIds")
            _require(isinstance(ids, list), f"blockers[{key}].ignoreAttributeIds 必须是数组")
        if "ignoreErrorPatterns" in blocker:
            patterns = blocker.get("ignoreErrorPatterns")
            _require(
                isinstance(patterns, list)
                and all(isinstance(pattern, str) for pattern in patterns),
                f"blockers[{key}].ignoreErrorPatterns 必须是字符串数组",
            )

    slots = rules.get("standard_slots")
    _require(isinstance(slots, list), "standard_slots 必须是数组")
    seen_slots: set[str] = set()
    for index, slot in enumerate(slots):
        _require(isinstance(slot, dict), f"standard_slots[{index}] 必须是对象")
        key = str(slot.get("key") or "").strip()
        _require(bool(key), f"standard_slots[{index}] 缺少 key")
        _require(key not in seen_slots, f"standard_slots key 重复: {key}")
        seen_slots.add(key)
        _require(
            isinstance(slot.get("label"), str) and bool(slot["label"].strip()),
            f"standard_slots[{key}].label 必填",
        )
        _validate_trigger(slot.get("trigger"), f"standard_slots[{key}].trigger")
        targets = slot.get("targets")
        _require(
            isinstance(targets, list) and bool(targets),
            f"standard_slots[{key}].targets 必须是非空数组",
        )
        seen_targets: set[int] = set()
        for target_index, target in enumerate(targets):
            where = f"standard_slots[{key}].targets[{target_index}]"
            _require(isinstance(target, dict), f"{where} 必须是对象")
            target_id = target.get("id")
            _require(
                isinstance(target_id, int) and not isinstance(target_id, bool) and target_id > 0,
                f"{where}.id 必须是正整数",
            )
            _require(target_id not in seen_targets, f"{where}.id 在槽位内重复: {target_id}")
            seen_targets.add(target_id)
            for bool_key in ("required", "dictionary"):
                if bool_key in target:
                    _require(
                        isinstance(target[bool_key], bool),
                        f"{where}.{bool_key} 必须是布尔值",
                    )
        if "attributeSource" in slot:
            _require(
                slot["attributeSource"] in ("stored", "effective"),
                f"standard_slots[{key}].attributeSource 只能是 stored 或 effective",
            )

    diagnostics = rules.get("diagnostics")
    _require(isinstance(diagnostics, dict), "diagnostics 必须是对象")
    gap_codes = diagnostics.get("gapCodes")
    _require(
        isinstance(gap_codes, list)
        and all(isinstance(code, str) and code.strip() for code in gap_codes),
        "diagnostics.gapCodes 必须是字符串数组",
    )
    ignore_rules = diagnostics.get("ignore", [])
    _require(isinstance(ignore_rules, list), "diagnostics.ignore 必须是数组")
    for index, rule in enumerate(ignore_rules):
        _require(
            isinstance(rule, dict) and bool(str(rule.get("code") or "").strip()),
            f"diagnostics.ignore[{index}] 缺少 code",
        )
        if "attributeId" in rule:
            _require(
                isinstance(rule["attributeId"], int)
                and not isinstance(rule["attributeId"], bool),
                f"diagnostics.ignore[{index}].attributeId 必须是整数",
            )
    templates = diagnostics.get("reasonTemplates", {})
    _require(isinstance(templates, dict), "diagnostics.reasonTemplates 必须是对象")
    if "storedUnmappedAttributes" in diagnostics:
        stored = diagnostics.get("storedUnmappedAttributes")
        _require(isinstance(stored, dict), "diagnostics.storedUnmappedAttributes 必须是对象")
        if "skipTitles" in stored:
            skip_titles = stored.get("skipTitles")
            _require(
                isinstance(skip_titles, list)
                and all(isinstance(title, str) for title in skip_titles),
                "diagnostics.storedUnmappedAttributes.skipTitles 必须是字符串数组",
            )


def load_attribute_status_rules(path: str | Path | None = None) -> dict[str, Any]:
    """读取并校验规则文件；文件变化（mtime/size）时自动重新加载。"""
    rules_path = Path(path) if path is not None else DEFAULT_RULES_PATH
    try:
        stat = rules_path.stat()
    except OSError as exc:
        raise AttributeStatusRulesError(f"属性状态规则文件不存在: {rules_path}") from exc
    stamp = (stat.st_mtime_ns, stat.st_size)
    cache_key = str(rules_path.resolve())
    cached = _RULES_CACHE.get(cache_key)
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        raw = rules_path.read_text(encoding="utf-8")
        rules = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise AttributeStatusRulesError(f"属性状态规则文件解析失败: {rules_path}: {exc}") from exc
    validate_attribute_status_rules(rules)
    _RULES_CACHE[cache_key] = (stamp, rules)
    return rules


# ============================================================================
# 本地只读类目 schema（绝不回退 Ozon 外网接口）
# ============================================================================


class LocalCategorySchema(payload_assembly.CategorySchema):
    """只读本地类目库的 schema 读取器，永不访问 Ozon 外网接口。

    - ``bilingual_attributes`` 只读 ``category_service.get_attributes_with_dict``；
    - ``attribute_values`` 只读本地字典表，缺失时记录 ``unavailable_dictionary_keys``；
    - ``allow_remote_dictionary = False`` 让品牌等大字典匹配跳过远程分页检索；
    - 结果按 ``(descriptionCategoryId, typeId[, attributeId])`` 缓存，同批商品复用。
    """

    allow_remote_dictionary = False

    def __init__(self, session=None):
        super().__init__(session)
        self._local_value_cache: dict[tuple[int, int, int], list[dict[str, Any]]] = {}
        self.unavailable_dictionary_keys: set[tuple[int, int, int]] = set()

    def bilingual_attributes(self, description_category_id, type_id) -> list[dict[str, Any]]:
        try:
            desc_id, type_id_int = int(description_category_id), int(type_id)
        except (TypeError, ValueError):
            return []
        key = (desc_id, type_id_int)
        if key in self._attr_cache:
            return self._attr_cache[key]
        attrs: list[dict[str, Any]] = []
        if self.session is not None:
            try:
                rows = category_service.get_attributes_with_dict(self.session, desc_id, type_id_int)
                attrs = [payload_assembly._normalize_category_attr(row) for row in rows]
            except Exception:  # noqa: BLE001 - 本地读取失败安全降级为空 schema
                attrs = []
        self._attr_cache[key] = attrs
        return attrs

    def attribute_values(
        self, description_category_id, type_id, attribute_id, local_only: bool = False
    ) -> list[dict[str, Any]]:
        try:
            desc_id, type_id_int, attr_id = (
                int(description_category_id), int(type_id), int(attribute_id)
            )
        except (TypeError, ValueError):
            return []
        key = (desc_id, type_id_int, attr_id)
        if key in self._local_value_cache:
            return self._local_value_cache[key]
        values: list[dict[str, Any]] = []
        dictionary_id = 0
        if self.session is not None:
            try:
                attr = category_service.find_attribute(
                    self.session, desc_id, type_id_int, attr_id
                )
                dictionary_id = int(getattr(attr, "dictionary_id", 0) or 0) if attr else 0
                if dictionary_id:
                    rows = category_service.find_dict_values(
                        self.session, dictionary_id, type_id_int, desc_id
                    )
                    values = [
                        {
                            "id": row.get("value_id"),
                            "value": row.get("value", ""),
                            "value_zh": row.get("value_zh", ""),
                            "value_ru": row.get("value_ru", ""),
                            "info": row.get("info", ""),
                        }
                        for row in rows
                    ]
            except Exception:  # noqa: BLE001 - 本地字典读取失败安全降级
                values = []
        if dictionary_id and not values:
            self.unavailable_dictionary_keys.add(key)
        self._local_value_cache[key] = values
        return values

    def is_dictionary_unavailable(self, description_category_id, type_id, attribute_id) -> bool:
        try:
            key = (int(description_category_id), int(type_id), int(attribute_id))
        except (TypeError, ValueError):
            return False
        return key in self.unavailable_dictionary_keys


# ============================================================================
# 通用判定辅助
# ============================================================================


def _payload():
    return payload_assembly


def _norm_attr_id(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return text


def _norm_title(value: Any) -> str:
    return payload_assembly._normalize_characteristic_title(str(value or ""))


def _is_non_empty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(_is_non_empty(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_is_non_empty(item) for item in value)
    return bool(value)


class _SafeFormat(dict):
    def __missing__(self, key):  # noqa: D105
        return ""


def _render(template: str, values: dict[str, Any]) -> str:
    safe = _SafeFormat({key: "" if value is None else value for key, value in values.items()})
    try:
        return str(template).format_map(safe)
    except (ValueError, KeyError, IndexError):
        return str(template)


def _dedupe_reasons(reasons: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for reason in reasons:
        text = str(reason or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def _values_by_attribute_id(attributes: Any) -> dict[Any, list[dict[str, Any]]]:
    """按属性 id 汇总非空可用值（复用 payload.build_ozon_attributes 的过滤口径）。"""
    if not isinstance(attributes, list):
        return {}
    try:
        built = payload_assembly.build_ozon_attributes(attributes)
    except Exception:  # noqa: BLE001 - 脏属性数据安全降级为空
        return {}
    grouped: dict[Any, list[dict[str, Any]]] = {}
    for attr in built:
        if not isinstance(attr, dict):
            continue
        attr_id = _norm_attr_id(attr.get("id"))
        if attr_id is None:
            continue
        values = attr.get("values") if isinstance(attr.get("values"), list) else []
        entries = [value for value in values if isinstance(value, dict)]
        if entries:
            grouped.setdefault(attr_id, []).extend(entries)
    return grouped


def _is_attribute_filled(values: list[dict[str, Any]] | None, *, dictionary_required: bool) -> bool:
    if not values:
        return False
    if dictionary_required:
        return any(
            value.get("dictionary_value_id") not in (None, "", 0, "0") for value in values
        )
    return any(
        value.get("dictionary_value_id") not in (None, "", 0, "0")
        or str(value.get("value") or "").strip()
        for value in values
    )


def _attribute_raw_value(attr: dict[str, Any]) -> str:
    for key in ("value", "sourceValue", "source_value"):
        value = attr.get(key)
        if _is_non_empty(value):
            return str(value).strip()
    values = attr.get("values")
    if isinstance(values, list):
        texts: list[str] = []
        for entry in values:
            if isinstance(entry, dict):
                value = entry.get("value")
                if _is_non_empty(value):
                    texts.append(str(value).strip())
            elif _is_non_empty(entry):
                texts.append(str(entry).strip())
        if texts:
            return ", ".join(texts)
    return ""


def _evaluate_trigger(trigger: Any, characteristics: list[dict[str, Any]]) -> tuple[bool, list[str]]:
    if not isinstance(trigger, dict):
        return False, []
    ttype = trigger.get("type")
    if ttype == "always":
        return True, []
    if ttype in ("any_of", "all_of"):
        collected: list[str] = []
        for condition in trigger.get("conditions") or []:
            hit, sources = _evaluate_trigger(condition, characteristics)
            if ttype == "any_of":
                if hit:
                    return True, sources
                continue
            if not hit:
                return False, []
            collected.extend(sources)
        if ttype == "any_of":
            return False, []
        return True, list(dict.fromkeys(collected))

    aliases = {
        _norm_title(alias) for alias in trigger.get("aliases") or [] if str(alias).strip()
    }
    if not aliases:
        return False, []
    suffix_required = ttype == "characteristic_quantity_suffix"
    hits: list[str] = []
    for entry in characteristics or []:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or "").strip()
        if not title or _norm_title(title) not in aliases:
            continue
        if suffix_required:
            _, quantity = payload_assembly.split_characteristic_color_value(entry.get("value"))
            if quantity is None:
                continue
        hits.append(title)
    return bool(hits), list(dict.fromkeys(hits))


def _matches_ignore_rule(
    ignore_rules: list[dict[str, Any]], code: str, attr_id: Any, title: str
) -> bool:
    for rule in ignore_rules:
        if not isinstance(rule, dict) or str(rule.get("code") or "") != code:
            continue
        if "attributeId" in rule and _norm_attr_id(rule.get("attributeId")) != attr_id:
            continue
        if "title" in rule and _norm_title(rule.get("title")) != _norm_title(title):
            continue
        if "titleContains" in rule:
            needle = str(rule.get("titleContains") or "").strip().lower()
            if needle and needle not in str(title or "").lower():
                continue
        return True
    return False


# ============================================================================
# 评估器
# ============================================================================


class AttributeStatusEvaluator:
    """属性状态评估器：同一实例内复用本地类目 schema 缓存，可批量评估多商品。"""

    def __init__(
        self,
        session=None,
        *,
        rules: dict[str, Any] | None = None,
        schema=None,
    ):
        self.session = session
        self.rules = rules if rules is not None else load_attribute_status_rules()
        validate_attribute_status_rules(self.rules)
        self.schema = schema if schema is not None else LocalCategorySchema(session)

    def evaluate(self, product: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(product, dict):
            return self._result("action", ["商品数据无效"])
        blockers = [
            blocker for blocker in self.rules.get("blockers") or []
            if isinstance(blocker, dict) and blocker.get("enabled", True)
        ]
        deferred: list[dict[str, Any]] = []
        action_reasons: list[str] = []
        for blocker in blockers:
            if blocker.get("type") in ("required_attributes", "publish_validation"):
                deferred.append(blocker)
                continue
            action_reasons.extend(self._check_light_blocker(blocker, product))
        if action_reasons:
            return self._result("action", _dedupe_reasons(action_reasons))

        desc_cat_id = product.get("descriptionCategoryId")
        type_id = product.get("typeId")
        schema_attrs = (
            self.schema.bilingual_attributes(desc_cat_id, type_id)
            if desc_cat_id and type_id
            else []
        )
        sim = copy.deepcopy(product)
        diagnostics: list[dict[str, Any]] = []
        mapping_cfg = (self.rules.get("evaluation") or {}).get("mapping") or {}
        item: dict[str, Any] = {}
        simulation_error = ""
        try:
            with payload_assembly.suppress_mapping_logs():
                payload_assembly.map_product_attributes(
                    sim,
                    self.schema,
                    diagnostics,
                    resolve_large_dictionaries=bool(
                        mapping_cfg.get("resolveLargeDictionaries", True)
                    ),
                    strip_placeholders=bool(
                        mapping_cfg.get("stripCharacteristicPlaceholders", True)
                    ),
                )
                item = payload_assembly.build_ozon_product_item(
                    sim, store_id=None, schema=self.schema, currency_code="CNY"
                )
        except Exception as exc:  # noqa: BLE001 - 单品脏数据不应阻断列表/详情
            simulation_error = str(exc)[:160]
            item = {}

        if item:
            for blocker in deferred:
                btype = blocker.get("type")
                if btype == "required_attributes":
                    action_reasons.extend(
                        self._check_required_attributes(blocker, item, schema_attrs)
                    )
                elif btype == "publish_validation":
                    action_reasons.extend(
                        self._check_publish_validation(blocker, sim, item, self.schema)
                    )
            if action_reasons:
                return self._result("action", _dedupe_reasons(action_reasons))

        gap_reasons = self._collect_gaps(product, sim, item, schema_attrs, diagnostics)
        if simulation_error:
            gap_reasons.insert(0, f"属性映射/组装异常，未能完成校验：{simulation_error}")
        if gap_reasons:
            return self._result("supplement", _dedupe_reasons(gap_reasons))
        return self._result("complete", [])

    # ----- blockers -----

    def _check_light_blocker(
        self, blocker: dict[str, Any], product: dict[str, Any]
    ) -> list[str]:
        btype = blocker.get("type")
        if btype == "category":
            reasons: list[str] = []
            id_fields = blocker.get("categoryIdFields") or ["descriptionCategoryId", "typeId"]
            if any(not _is_non_empty(product.get(field)) for field in id_fields):
                reasons.append(
                    blocker.get("missingCategoryIdsReason") or "未匹配类目：缺少类目 ID"
                )
            match_field = blocker.get("categoryMatchField") or "categoryMatch"
            matched_field = blocker.get("categoryMatchedField") or "matched"
            category_match = product.get(match_field)
            if (
                isinstance(category_match, dict)
                and matched_field in category_match
                and not category_match.get(matched_field)
            ):
                reasons.append(
                    blocker.get("categoryMatchFalseReason") or "未匹配类目：自动类目匹配未通过"
                )
            return reasons
        if btype == "required_text":
            fields = blocker.get("fields") or []
            if any(not _is_non_empty(product.get(field)) for field in fields):
                return [str(blocker.get("reason") or "缺少必填文本")]
            return []
        if btype == "min_list_items":
            field = str(blocker.get("field") or "")
            value = product.get(field)
            if isinstance(value, (list, tuple, set)):
                count = sum(1 for item in value if _is_non_empty(item))
            else:
                count = 1 if _is_non_empty(value) else 0
            min_count = int(blocker.get("minCount", 1) or 0)
            if count < min_count:
                return [str(blocker.get("reason") or f"缺少 {field}")]
            return []
        if btype == "any_non_empty":
            fields = blocker.get("fields") or []
            if any(_is_non_empty(product.get(field)) for field in fields):
                return []
            return [str(blocker.get("reason") or "缺少商品详情")]
        return []

    def _check_required_attributes(
        self,
        blocker: dict[str, Any],
        item: dict[str, Any],
        schema_attrs: list[dict[str, Any]],
    ) -> list[str]:
        if not schema_attrs:
            # 本地类目库没有该类目 schema：安全降级，不误判缺必填
            return []
        ignored = {
            _norm_attr_id(attr_id) for attr_id in blocker.get("ignoreAttributeIds") or []
        }
        present = _values_by_attribute_id(item.get("attributes"))
        missing: list[tuple[Any, str]] = []
        for attr in schema_attrs:
            if not isinstance(attr, dict):
                continue
            if not (attr.get("is_required") or attr.get("required")):
                continue
            attr_id = _norm_attr_id(attr.get("id"))
            if attr_id is None or attr_id in ignored:
                continue
            if _is_attribute_filled(
                present.get(attr_id),
                dictionary_required=bool(attr.get("dictionary_id")),
            ):
                continue
            label = str(attr.get("name_zh") or attr.get("name") or attr_id)
            missing.append((attr_id, label))
        if not missing:
            return []
        separator = str(blocker.get("separator") or "、")
        item_format = str(blocker.get("itemFormat") or "{label} ({id})")
        items_text = separator.join(
            _render(item_format, {"label": label, "id": attr_id})
            for attr_id, label in missing
        )
        return [f"{blocker.get('reasonPrefix') or ''}{items_text}"]

    def _check_publish_validation(
        self,
        blocker: dict[str, Any],
        sim: dict[str, Any],
        item: dict[str, Any],
        schema,
    ) -> list[str]:
        try:
            validation = payload_assembly.validate_ozon_product_items(sim, [item], schema=schema)
        except Exception:  # noqa: BLE001 - 校验异常安全降级，不阻断列表
            return []
        if validation.get("valid") or validation.get("skipped"):
            return []
        ignore_patterns = [
            str(pattern).lower()
            for pattern in blocker.get("ignoreErrorPatterns") or []
            if str(pattern).strip()
        ]
        errors: list[str] = []
        for raw_error in validation.get("errors") or []:
            text = re.sub(r"^item\[\d+\]\s*", "", str(raw_error)).strip()
            if not text:
                continue
            if any(pattern in text.lower() for pattern in ignore_patterns):
                continue
            errors.append(text)
        if not errors:
            return []
        separator = str(blocker.get("errorSeparator") or "；")
        return [f"{blocker.get('reasonPrefix') or ''}{separator.join(errors)}"]

    # ----- gaps -----

    def _collect_gaps(
        self,
        product: dict[str, Any],
        sim: dict[str, Any],
        item: dict[str, Any],
        schema_attrs: list[dict[str, Any]],
        diagnostics: list[dict[str, Any]],
    ) -> list[str]:
        rules = self.rules
        reasons: list[str] = []
        schema_by_id = {
            _norm_attr_id(attr.get("id")): attr
            for attr in schema_attrs
            if isinstance(attr, dict) and attr.get("id") is not None
        }
        slots = [
            slot for slot in rules.get("standard_slots") or []
            if isinstance(slot, dict) and slot.get("enabled", True)
        ]

        required_target_ids: set[Any] = set()
        optional_target_ids: set[Any] = set()
        for slot in slots:
            for target in slot.get("targets") or []:
                if not isinstance(target, dict):
                    continue
                target_id = _norm_attr_id(target.get("id"))
                if target_id is None:
                    continue
                if target.get("required", True):
                    required_target_ids.add(target_id)
                else:
                    optional_target_ids.add(target_id)
        optional_target_ids -= required_target_ids

        stored_values = _values_by_attribute_id(product.get("attributes"))
        effective_values = _values_by_attribute_id(item.get("attributes"))
        characteristics = payload_assembly.extract_characteristics(sim)
        reason_templates = rules.get("reasonTemplates") or {}
        target_format = str(reason_templates.get("targetFormat") or "{label} {id}")
        targets_separator = str(reason_templates.get("targetsSeparator") or "、")
        sources_separator = str(reason_templates.get("sourcesSeparator") or "、")
        slot_in_schema_only = bool(
            (rules.get("evaluation") or {}).get("slotTargetInSchemaOnly", False)
        )

        reported_titles: set[str] = set()
        slot_source_titles: set[str] = set()
        for slot in slots:
            triggered, sources = _evaluate_trigger(slot.get("trigger"), characteristics)
            if not triggered:
                continue
            source_key = slot.get("attributeSource") or "stored"
            values_source = effective_values if source_key == "effective" else stored_values
            missing_targets: list[str] = []
            for target in slot.get("targets") or []:
                if not isinstance(target, dict) or not target.get("required", True):
                    continue
                target_id = _norm_attr_id(target.get("id"))
                if target_id is None:
                    continue
                schema_attr = schema_by_id.get(target_id)
                if slot_in_schema_only and schema_attrs and schema_attr is None:
                    # 该属性不属于当前类目 schema，不应作为本类目的补充要求
                    continue
                dictionary_required = bool(target.get("dictionary")) or bool(
                    schema_attr and schema_attr.get("dictionary_id")
                )
                if _is_attribute_filled(
                    values_source.get(target_id), dictionary_required=dictionary_required
                ):
                    continue
                label = (
                    target.get("label")
                    or (schema_attr or {}).get("name_zh")
                    or (schema_attr or {}).get("name")
                    or target_id
                )
                missing_targets.append(
                    _render(target_format, {"label": label, "id": target_id})
                )
            if not missing_targets:
                continue
            template_key = "slotMissingWithSource" if sources else "slotMissing"
            template = reason_templates.get(template_key) or "{targets} 未填入"
            reasons.append(
                _render(
                    template,
                    {
                        "slot": slot.get("label") or slot.get("key") or "",
                        "targets": targets_separator.join(missing_targets),
                        "sources": sources_separator.join(sources),
                    },
                )
            )
            slot_source_titles.update(_norm_title(title) for title in sources)

        diagnostics_cfg = rules.get("diagnostics") or {}
        gap_codes = {str(code) for code in diagnostics_cfg.get("gapCodes") or []}
        ignore_rules = [
            rule for rule in diagnostics_cfg.get("ignore") or [] if isinstance(rule, dict)
        ]
        diag_templates = diagnostics_cfg.get("reasonTemplates") or {}
        ignore_optional = bool(diagnostics_cfg.get("ignoreOptionalTargetDiagnostics", True))
        skip_unavailable = bool(
            diagnostics_cfg.get("skipGapWhenLocalDictionaryMissing", True)
        )
        stored_cfg = diagnostics_cfg.get("storedUnmappedAttributes") or {}
        skip_titles = {
            _norm_title(title) for title in stored_cfg.get("skipTitles") or []
        }
        desc_cat_id = product.get("descriptionCategoryId")
        type_id = product.get("typeId")
        schema_missing = bool(desc_cat_id and type_id and not schema_attrs)

        for diagnostic in diagnostics:
            if not isinstance(diagnostic, dict):
                continue
            code = str(diagnostic.get("code") or "")
            if code not in gap_codes:
                continue
            # 本地缺类目 schema/字典时映射无法判定，诊断不作为商品缺口
            if schema_missing and skip_unavailable:
                continue
            attr_id = _norm_attr_id(diagnostic.get("attributeId"))
            title = str(diagnostic.get("title") or "")
            if _matches_ignore_rule(ignore_rules, code, attr_id, title):
                continue
            if (
                ignore_optional
                and code == "dictionary_value_unmatched"
                and attr_id in optional_target_ids
            ):
                continue
            if (
                skip_unavailable
                and code == "dictionary_value_unmatched"
                and attr_id is not None
                and hasattr(self.schema, "is_dictionary_unavailable")
                and self.schema.is_dictionary_unavailable(desc_cat_id, type_id, attr_id)
            ):
                continue
            if title and _norm_title(title) in skip_titles:
                continue
            template = diag_templates.get(code)
            if template:
                reason = _render(
                    template,
                    {
                        "title": title,
                        "value": diagnostic.get("value", ""),
                        "attributeId": "" if attr_id is None else attr_id,
                        "code": code,
                    },
                )
            else:
                reason = str(diagnostic.get("message") or code)
            if reason.strip():
                reasons.append(reason)
                if title:
                    reported_titles.add(_norm_title(title))

        if stored_cfg.get("enabled", True):
            stored_template = str(
                stored_cfg.get("reasonTemplate")
                or "属性「{title}: {value}」未映射到类目属性（id 为空）"
            )
            for attr in product.get("attributes") or []:
                if not isinstance(attr, dict):
                    continue
                if attr.get("id") or attr.get("attrId") or attr.get("attribute_id"):
                    continue
                title = str(attr.get("name") or attr.get("title") or "").strip()
                if not title:
                    continue
                normalized_title = _norm_title(title)
                if (
                    normalized_title in skip_titles
                    or normalized_title in reported_titles
                    or normalized_title in slot_source_titles
                ):
                    continue
                value = _attribute_raw_value(attr)
                if not _is_non_empty(value):
                    continue
                reasons.append(_render(stored_template, {"title": title, "value": value}))

        return reasons

    def _result(self, code: str, reasons: list[str]) -> dict[str, Any]:
        statuses = self.rules.get("statuses") or {}
        entry = statuses.get(code) if isinstance(statuses, dict) else None
        label = str((entry or {}).get("label") or code)
        return {
            "attributeStatus": code,
            "attributeStatusLabel": label,
            "attributeStatusReasons": list(reasons),
        }


def evaluate_product_attribute_status(
    product: dict[str, Any],
    *,
    session=None,
    rules: dict[str, Any] | None = None,
    schema=None,
) -> dict[str, Any]:
    """评估单个商品并返回 ``attributeStatus/attributeStatusLabel/attributeStatusReasons``。"""
    evaluator = AttributeStatusEvaluator(session=session, rules=rules, schema=schema)
    return evaluator.evaluate(product)


def attach_attribute_status(
    product: dict[str, Any], evaluator: AttributeStatusEvaluator
) -> dict[str, Any]:
    """返回带属性状态字段的商品副本（不修改入参）。"""
    status = evaluator.evaluate(product)
    return {**product, **status}
