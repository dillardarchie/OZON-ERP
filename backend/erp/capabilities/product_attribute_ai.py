"""Platform-neutral attribute proposal contract for the existing product AI channel."""
from __future__ import annotations

import json
from typing import Any, Callable, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .product_vision import clean_text

PROMPT_VERSION = "product-attributes-v1"


class AttributePolicy(Protocol):
    def visual_value(self, field: dict[str, Any], fact: dict[str, Any], proposal: dict[str, Any]) -> dict[str, Any] | None:
        """Return a schema-valid review value, or decline this visual evidence."""


def source_links(*values: Any) -> list[str]:
    """Keep public-looking item references for context, never fetch them or send tracking/credentials."""
    links: list[str] = []
    for value in values:
        for candidate in (value[:8] if isinstance(value, list) else [value]):
            raw = candidate.get("url") if isinstance(candidate, dict) else candidate
            if not isinstance(raw, str) or len(raw) > 1000 or any(ch.isspace() or ch == "\\" for ch in raw):
                continue
            try:
                parts = urlsplit(raw)
                if (parts.scheme not in {"http", "https"} or not parts.hostname or "." not in parts.hostname
                        or parts.username is not None or parts.password is not None
                        or parts.port not in (None, 80, 443)):
                    continue
                queries = [(key, text) for key, text in parse_qsl(parts.query) if key.lower() in {
                    "id", "itemid", "offerid", "productid"} and text.isascii() and text.isdigit()]
                link = urlunsplit((parts.scheme, parts.hostname, parts.path, urlencode(queries), ""))
            except ValueError:
                continue
            if link not in links:
                links.append(link)
            if len(links) == 4:
                return links
    return links


def _match_text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _validated_proposals(raw: Any, fields: list[dict[str, Any]], facts: list[dict[str, Any]],
                         policy: AttributePolicy) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("模型未返回属性对象")
    indexed = {str(field["id"]): field for field in fields}
    facts_by_id = {fact["id"]: fact for fact in facts if fact["usableForAttributes"]}
    grounded = {}
    for key, proposal in raw.items():
        if not isinstance(proposal, dict):
            continue
        attr_id = str(key)
        if attr_id not in indexed:
            aliases = [key_id for key_id, field in indexed.items() if _match_text(attr_id) in {
                _match_text(label) for label in (field.get("name"), field.get("name_zh"), *(field.get("labels") or ()))
                if isinstance(label, str) and label}]
            if len(aliases) != 1 or aliases[0] in raw:
                continue
            attr_id = aliases[0]
        if attr_id in grounded:
            continue
        if proposal.get("status") == "no_evidence":
            grounded[attr_id] = {"status": "no_evidence", "reason": clean_text(proposal.get("reason"), 100)}
            continue
        source = proposal.get("source")
        if source != "visual":
            # Text evidence and legacy image proposals keep their platform-specific validator.
            # The shared contract adds strict provenance before handing visual proposals to it.
            grounded[attr_id] = dict(proposal)
            continue
        confidence = proposal.get("confidence", 0.85)
        if type(confidence) not in (int, float) or not 0.75 <= confidence <= 1:
            continue
        reason = clean_text(proposal.get("reason"), 160)
        fact_id = proposal.get("fact_id")
        fact = facts_by_id.get(fact_id) if isinstance(fact_id, str) else None
        value = policy.visual_value(indexed[attr_id], fact, proposal) if fact else None
        if value and confidence >= 0.85:
            grounded[attr_id] = {**value, "source": "visual", "image_index": fact["imageIndex"],
                                 "vision_fact_id": fact_id, "quote": f"{fact['value']} · {fact['evidence']}",
                                 "confidence": min(confidence, fact["confidence"]),
                                 "reason": reason or "来自商品主体可见特征，待人工核对。"}
    return grounded


def generate(request: dict[str, Any], vision: dict[str, Any] | None, policy: AttributePolicy, *,
             call: Callable[..., str], parse: Callable[[str], dict[str, Any]], params: dict[str, Any]) -> dict[str, Any]:
    """Enrich the existing copy/attribute request and validate proposal provenance once."""
    fields = request.get("pending_attributes") or []
    facts = (vision or {}).get("facts") or []
    if fields:
        request = {**request, "attribute_contract": PROMPT_VERSION,
                   "visual_analysis": {"status": (vision or {}).get("status", "not_run"), "facts": facts}}
    reply = parse(call("product_optimization", json.dumps(request, ensure_ascii=False), params))
    raw = reply.get("attributes")
    if fields and isinstance(raw, dict):
        reply["attributes"] = _validated_proposals(raw, fields, facts, policy)
    return reply
