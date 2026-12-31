"""Paired rich content: actual delivered manifest, parsing rules, original selection."""
from __future__ import annotations

import io
import json
import urllib.error

import pytest

from erp.modules.content_optimizer import product_context, rich_content_ai
from erp.modules.content_optimizer.product_context import parse_paired_rich_blocks, parse_text_rich_blocks
from erp.shared import ai_service, ai_protocol


def _png(seed: int = 0) -> bytes:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (120, 160), (40 + seed * 15 % 200, 90, 160 - seed * 10 % 120))
    ImageDraw.Draw(image).rectangle((15 + seed, 20, 60 + seed, 90), fill=(255, 255, 255))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._payload = payload
        self.headers = {"Content-Type": "image/png"}

    def read(self, limit: int = -1) -> bytes:
        return self._payload if limit is None or limit < 0 else self._payload[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _manifest_bytes(urls: list[str], monkeypatch, failed: set[str] | None = None,
                    oversized: set[str] | None = None) -> None:
    failed = failed or set()
    oversized = oversized or set()
    known = {url: _png(index) for index, url in enumerate(urls)}

    def urlopen(request, timeout=0):
        url = getattr(request, "full_url", request)
        if url in failed:
            raise urllib.error.URLError("boom")
        if url in oversized:
            return _FakeResponse(b"x" * 6_000_001)
        if url not in known:
            raise urllib.error.URLError("unknown")
        return _FakeResponse(known[url])

    monkeypatch.setattr(ai_service.urllib.request, "urlopen", urlopen)


def test_deliver_images_returns_actual_manifest_and_excludes_failures(monkeypatch):
    good = [f"https://ir.ozone.ru/s3/{name}.png" for name in ("a", "b", "c", "d")]
    bad_http = "http://ir.ozone.ru/s3/http.png"
    oversized = "https://ir.ozone.ru/s3/big.png"
    failed = good[1]
    _manifest_bytes(good + [bad_http, oversized], monkeypatch, failed={failed}, oversized={oversized})
    result = ai_service.deliver_images(
        [good[0], bad_http, failed, oversized, good[2], good[0], good[3]], limit=4, max_bytes=6_000_000)
    delivered = result["delivered"]
    assert [row["image_id"] for row in delivered] == ["p1", "p2", "p3"]
    assert [row["originalUrl"] for row in delivered] == [good[0], good[2], good[3]]
    assert [row["index"] for row in delivered] == [1, 2, 3]
    reasons = {row["originalUrl"]: row["reason"] for row in result["excluded"]}
    assert reasons[bad_http] == "invalid_url"
    assert reasons[failed].startswith("download_failed")
    assert reasons[oversized] == "too_large"
    assert reasons[good[0]] == "duplicate_url"
    assert len(result["parts"]) == 3
    assert result["parts"][0]["type"] == "image_url"
    assert result["parts"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert delivered[0]["thumbUrl"].startswith("data:image/jpeg;base64,")
    assert delivered[0]["thumbSha256"] and delivered[0]["bytes"] == len(_png(0))

    manifest = ai_service.inline_images([good[0], failed, good[2]], limit=4)
    assert isinstance(manifest, list)
    assert [row["image_id"] for row in manifest] == ["p1", "p2"]
    assert [row["originalUrl"] for row in manifest] == [good[0], good[2]]


def test_deliver_images_limits_to_four_and_never_falls_back_to_remote(monkeypatch):
    urls = [f"https://ir.ozone.ru/s3/{i}.png" for i in range(6)]
    _manifest_bytes(urls, monkeypatch)
    delivered = ai_service.deliver_images(urls, limit=10, allow_remote_fallback=True)["delivered"]
    assert len(delivered) == 4 and [row["image_id"] for row in delivered] == ["p1", "p2", "p3", "p4"]
    _manifest_bytes(urls, monkeypatch, failed=set(urls))
    failed = ai_service.deliver_images(urls, limit=4, allow_remote_fallback=True)
    assert failed["delivered"] == [] and failed["parts"] == []
    assert {row["reason"].split(":")[0] for row in failed["excluded"]} == {"download_failed"}


def _capture_complete(monkeypatch):
    captured: list[dict] = []

    def fake_complete(cfg, messages, **kwargs):
        captured.append({"cfg": cfg, "messages": messages, **kwargs})
        return ai_protocol.TextResult(
            text='{"rich_blocks":[]}', model="actual-model",
            protocol="responses", usage={"input_tokens": 12, "output_tokens": 34})

    monkeypatch.setattr(ai_service, "complete", fake_complete)
    monkeypatch.setattr(ai_service, "get_ai_config", lambda purpose: {
        "api_key": "fixture", "base_url": "https://relay.example/v1", "model": f"{purpose}-configured",
        "provider": "relay"})
    return captured


def test_generate_interleaves_image_id_text_and_image_and_returns_meta(monkeypatch):
    captured = _capture_complete(monkeypatch)
    monkeypatch.setattr(ai_service, "deliver_images", lambda urls, **kw: {
        "parts": [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{i}"}}
                  for i in range(min(2, len(urls)))],
        "delivered": [
            {"image_id": f"p{i + 1}", "index": i + 1, "originalUrl": urls[i], "url": urls[i]}
            for i in range(min(2, len(urls)))
        ],
        "excluded": [{"originalUrl": urls[2], "reason": "download_failed"}],
    })
    payload = json.dumps({"outputs": {"rich_blocks": {"minBlocks": 1, "maxBlocks": 4, "format": "paired_v1"}}})
    out = ai_service.generate("product_optimization", payload, {
        "purpose": "vision", "output_protocol": "paired_v1",
        "image_urls": ["https://ir.ozone.ru/s3/a.jpg", "https://ir.ozone.ru/s3/b.jpg",
                       "https://ir.ozone.ru/s3/c.jpg"],
    })
    assert out.startswith("{")
    assert len(captured) == 1
    call = captured[0]
    assert call["max_tokens"] == 2200
    assert call["retries"] == 1
    user_content = call["messages"][1]["content"]
    assert user_content[0]["type"] == "text"
    assert user_content[1] == {"type": "text", "text": "image_id: p1"}
    assert user_content[2]["type"] == "image_url"
    assert user_content[3] == {"type": "text", "text": "image_id: p2"}
    assert user_content[4]["type"] == "image_url"
    meta = ai_service.consume_generation_meta()
    assert meta["provider"] and meta["model"] == "actual-model" and meta["protocol"] == "responses"
    assert meta["usage"] == {"input_tokens": 12, "output_tokens": 34}
    assert meta["actualImageCount"] == 2 and meta["delivered_images"][0]["image_id"] == "p1"
    assert meta["excluded_images"][0]["reason"] == "download_failed"
    assert meta["prompt_version"] == "paired_v1" and meta["max_tokens"] == 2200


def test_generate_all_image_download_failures_degrades_without_remote_url(monkeypatch):
    captured = _capture_complete(monkeypatch)
    monkeypatch.setattr(ai_service, "deliver_images", lambda urls, **kw: {
        "parts": [], "delivered": [], "excluded": [{"originalUrl": url, "reason": "download_failed"}
                                                   for url in urls]})
    ai_service.generate("product_optimization", "{}", {
        "purpose": "vision", "image_urls": ["https://ir.ozone.ru/s3/a.jpg"], "output_protocol": "paired_v1"})
    assert isinstance(captured[0]["messages"][1]["content"], str)
    meta = ai_service.consume_generation_meta()
    assert meta["actualImageCount"] == 0 and meta["delivered_images"] == []
    assert meta["degrade_reason"] == "image_delivery_failed"


def test_generate_max_tokens_by_action_and_timeout_not_retried(monkeypatch):
    captured = _capture_complete(monkeypatch)
    cases = [
        ('{"outputs":{"attributes":true}}', 3400),
        ('{"outputs":{"rich_blocks":true}}', 2200),
        ('{"outputs":{"rich_blocks":true,"title":true}}', 2440),
        ('{"outputs":{"title":true,"description":true,"rich_blocks":true,"attributes":true}}', 6000),
    ]
    for text, expected in cases:
        ai_service.generate("product_optimization", text)
        assert captured[-1]["max_tokens"] == expected

    calls = []

    def timeout_open(request, timeout=0):
        calls.append(1)
        raise TimeoutError("slow")

    monkeypatch.setattr(ai_protocol, "_open", timeout_open)
    with pytest.raises(RuntimeError, match="未自动重试|超时"):
        ai_protocol.complete({"api_key": "fixture", "base_url": "https://relay.example/v1", "model": "m"},
                             [{"role": "user", "content": "x"}], retries=2)
    assert len(calls) == 1


def test_parse_paired_rich_blocks_requires_exact_delivered_coverage_and_grounding():
    delivered = [{"image_id": f"p{i + 1}", "index": i + 1,
                  "originalUrl": f"https://ir.ozone.ru/s3/{i + 1}.jpg"} for i in range(2)]
    basis = {"title": "Кровать из джута, 47x33 см", "description": "Подушка съёмная"}
    blocks = [
        {"image_id": "p2", "title": "Материал", "text": "Плотный джут и съёмная подушка.",
         "fact_ids": ["title", "description"]},
        {"image_id": "p1", "title": "Размеры", "text": "Размер 47x33 см подтверждён описанием.",
         "fact_ids": ["title"]},
    ]
    parsed = parse_paired_rich_blocks(blocks, delivered, basis)
    assert [row["image_id"] for row in parsed["blocks"]] == ["p1", "p2"]
    assert parsed["blocks"][0]["url"] == delivered[0]["originalUrl"]

    omitted = parse_paired_rich_blocks(blocks[1:2], delivered, basis,
                                       omitted=[{"image_id": "p2", "reason": "дубликат"}])
    assert [row["image_id"] for row in omitted["blocks"]] == ["p1"]
    assert omitted["omitted"] == [{"image_id": "p2", "reason": "дубликат"}]

    def rejects(rows, omitted_value=None):
        with pytest.raises(ValueError):
            parse_paired_rich_blocks(rows, delivered, basis, omitted=omitted_value)

    rejects(blocks[:1])  # p2 missing and not omitted
    rejects(blocks[:1], [{"image_id": "p2", "reason": ""}])
    rejects([blocks[0], blocks[0]])
    rejects([{**blocks[0], "image_id": "p9"}])
    rejects([{**blocks[0], "fact_ids": ["nope"]}])
    rejects([{**blocks[0], "title": "Цена 999 рублей"}])
    rejects([{**blocks[0], "text": "Товар не является упаковкой для хранения."}])
    rejects([{**blocks[0], "text": "Новая новинка с большим удобным корпусом."},
             {**blocks[1], "text": "Новая новинка с большим удобным корпусом."}])
    rejects([{**blocks[0], "title": "Размер 99 см", "text": "Точный размер 99 см по описанию."}],
            [{"image_id": "p2", "reason": "ok"}])
    rejects([{**blocks[0], "text": "Подробности на https://example.com"}],
            [{"image_id": "p2", "reason": "ok"}])


def test_numeric_rich_claim_requires_its_supporting_fact_id():
    delivered = [{"image_id": "p1", "index": 1, "originalUrl": "https://ir.ozone.ru/s3/1.jpg"}]
    basis = {"title": "Комплект размером 47x33 см", "description": "Удобный домашний товар"}
    block = {
        "image_id": "p1",
        "title": "Размер 47x33 см",
        "text": "Практичный товар для ежедневного использования дома.",
        "fact_ids": ["title"],
    }

    parsed = parse_paired_rich_blocks([block], delivered, basis)
    assert parsed["blocks"][0]["fact_ids"] == ["title"]

    for fact_ids in (None, "", [], ["description"]):
        with pytest.raises(ValueError, match="无依据数字"):
            parse_paired_rich_blocks([{**block, "fact_ids": fact_ids}], delivered, basis)

    with pytest.raises(ValueError, match="不存在的 fact_id"):
        parse_paired_rich_blocks([{**block, "fact_ids": ["missing"]}], delivered, basis)


def test_non_numeric_rich_claim_can_omit_fact_ids():
    delivered = [{"image_id": "p1", "index": 1, "originalUrl": "https://ir.ozone.ru/s3/1.jpg"}]
    block = {
        "image_id": "p1",
        "title": "Обзор",
        "text": "Практичный товар для ежедневного использования дома.",
    }

    parsed = parse_paired_rich_blocks([block], delivered, {"title": "Товар"})

    assert parsed["blocks"][0]["fact_ids"] == []


def test_rich_prompt_requires_numeric_claims_to_match_cited_fact_ids():
    system_prompt, _ = ai_service.prompts(
        "product_optimization",
        '{"outputs":{"rich_blocks":{"format":"text_only"}}}',
    )

    assert "每个标题/正文中的数字都必须出现在该块 fact_ids 所引用资料中" in system_prompt
    assert "若无对应资料则删除数字或省略该说法" in system_prompt


def test_parse_text_blocks_rejects_image_bound_output():
    basis = {"title": "Товар"}
    good = parse_text_rich_blocks([{"title": "Обзор", "text": "Удобный товар для ежедневного использования."}], basis)
    assert len(good) == 1
    for row in (
        {"title": "Обзор", "text": "Удобный товар для ежедневного использования.", "image_id": "p1"},
        {"title": "Обзор", "text": "Удобный товар для ежедневного использования.", "image_url": "https://x/a.jpg"},
        {"title": "Обзор", "text": "Удобный товар для ежедневного использования.", "source": "image:1"},
        {"title": "Обзор", "text": "Удобный товар для ежедневного использования.", "source": "image"},
    ):
        with pytest.raises(ValueError):
            parse_text_rich_blocks([row], basis)
    with pytest.raises(ValueError):
        parse_text_rich_blocks([], basis)
    with pytest.raises(ValueError):
        parse_paired_rich_blocks([], [], basis)


def test_select_original_images_excludes_color_story_cover_and_duplicates(monkeypatch):
    good = [f"https://ir.ozone.ru/s3/{i}.jpg" for i in range(4)]
    duplicate_pixels = "https://ir.ozone.ru/s3/dup-pixels.jpg"
    color = "https://ir.ozone.ru/s3/color.jpg"
    cover = "https://ir.ozone.ru/s3/cover.jpg"
    bad_host = "https://evil.example/s3/bad.jpg"
    query = good[0] + "?token=1"
    bytes_by_url = {
        good[0]: _png(0), duplicate_pixels: _png(0), good[1]: _png(1),
        good[2]: _png(2), good[3]: _png(3), color: _png(4), cover: _png(5), bad_host: _png(6),
    }
    monkeypatch.setattr("erp.modules.media.images.fetch_image_bytes", lambda url: bytes_by_url.get(url))
    info = {"color_image": color}
    attrs = [{"id": 21845, "values": [{"value": cover}]}]
    gallery = [bad_host, query, good[0], color, cover, duplicate_pixels, good[1], good[2], good[3]]
    selection = product_context.select_original_images(info, attrs, gallery, max_images=4)
    assert [row["url"] for row in selection["selected"]] == good
    assert [row["image_id"] for row in selection["selected"]] == ["p1", "p2", "p3", "p4"]
    assert [row["index"] for row in selection["selected"]] == [1, 2, 3, 4]
    reasons = {row["url"]: row["reason"] for row in selection["skipped"]}
    assert reasons[bad_host] == "url_not_allowed"
    assert reasons[query] == "url_not_allowed"
    assert reasons[color] == "color_image"
    assert reasons[cover] == "video_cover"
    assert reasons[duplicate_pixels] == "duplicate_image"
    assert selection["manualReview"] is False and selection["validCount"] == 4

    small = product_context.select_original_images({}, [], [good[0], good[1]])
    assert small["manualReview"] is True and small["validCount"] == 2
    assert "人工复核" in small["notes"][0]

    empty = product_context.select_original_images({}, [], [bad_host])
    assert empty["selected"] == [] and empty["validCount"] == 0
    assert "补充" in empty["notes"][0]


def test_ai_generate_rich_content_uses_meta_manifest_or_text_degrade(monkeypatch):
    monkeypatch.setattr(ai_service, "get_ai_config", lambda purpose: {
        "api_key": "x", "base_url": "https://relay.example/v1", "model": "m"})
    monkeypatch.setattr(ai_service, "complete", lambda *a, **k: ai_protocol.TextResult(
        json.dumps({"rich_blocks": [
            {"image_id": "p1", "title": "Обзор", "text": "Удобная модель для ежедневного использования."}],
            "omitted": []}), "m", "responses", {}))
    monkeypatch.setattr(ai_service, "deliver_images", lambda urls, **kw: {
        "parts": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}],
        "delivered": [{"image_id": "p1", "index": 1, "originalUrl": urls[0], "url": urls[0]}],
        "excluded": []})
    document = rich_content_ai.ai_generate_rich_content(
        "Кровать", "Описание", [{"value": "джут"}], ["https://ir.ozone.ru/s3/a.jpg"])
    assert document and document["content"][0]["type"] == "chess"
    assert document["content"][0]["blocks"][0]["img"]["src"] == "https://ir.ozone.ru/s3/a.jpg"

    monkeypatch.setattr(ai_service, "deliver_images", lambda urls, **kw: {
        "parts": [], "delivered": [], "excluded": [{"originalUrl": url, "reason": "download_failed"}
                                                   for url in urls]})
    monkeypatch.setattr(ai_service, "complete", lambda *a, **k: ai_protocol.TextResult(
        json.dumps({"rich_blocks": [
            {"image_id": "p1", "title": "Обзор", "text": "Удобная модель для ежедневного использования."}]}),
        "m", "responses", {}))
    assert rich_content_ai.ai_generate_rich_content(
        "Кровать", "Описание", [{"value": "джут"}], ["https://ir.ozone.ru/s3/a.jpg"]) is None


def test_inspect_rich_content_classifies_live_11254_states():
    valid = rich_content_ai.build_paired_rich_content(
        [{"image_id": "p1", "title": "Обзор", "text": "Удобная модель для ежедневного использования."}],
        [{"image_id": "p1", "url": "https://ir.ozone.ru/s3/a.jpg"}])
    attrs = [{"id": 11254, "values": [{"value": json.dumps(valid, ensure_ascii=False)}]}]
    ok = rich_content_ai.inspect_rich_content({}, attrs, {})
    assert ok["exists"] and ok["valid"] and ok["status"] == "valid" and len(ok["digest"]) == 64

    missing = rich_content_ai.inspect_rich_content({}, [], {})
    assert not missing["exists"] and not missing["valid"] and missing["status"] == "missing"

    for label, raw, status in [
        ("bad json", "{broken", "corrupt"),
        ("empty", "", "empty"),
        ("null", "null", "empty"),
        ("string version", json.dumps({**valid, "version": "0.3"}), "legacy_string_version"),
        ("legacy list", json.dumps({"version": 0.3, "content": [
            {"widgetName": "raImageList", "images": ["https://x/a.jpg"]}]}), "legacy_unsupported_widget"),
    ]:
        state = rich_content_ai.inspect_rich_content(
            {}, [{"id": 11254, "values": [{"value": raw}]}], {})
        assert state["exists"] and not state["valid"] and state["status"] == status, label
        assert state["raw"] is not None and len(state["digest"]) == 64
        assert state["reason"]

    corrupt = rich_content_ai.inspect_rich_content(
        {}, [{"id": 11254, "values": [{"value": "{broken"}]}], {})
    same = rich_content_ai.inspect_rich_content(
        {}, [{"id": 11254, "values": [{"value": "{broken"}]}], {})
    assert corrupt["digest"] == same["digest"]
