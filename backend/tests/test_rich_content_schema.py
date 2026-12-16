"""Ozon rich-content V03 schema + single paired-layout pipeline checks."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator

from erp.modules.catalog import normalize
from erp.modules.rich_content import service as rich_service
from erp.modules.rich_content.service import RichContentError, build_paired_rich_content

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "utils" / "RichContent" / "schema.json"


def _images(count: int) -> list[dict[str, object]]:
    return [
        {"image_id": f"p{i + 1}", "index": i + 1,
         "originalUrl": f"https://ir.ozone.ru/s3/photo-{i + 1}.jpg",
         "url": f"https://ir.ozone.ru/s3/photo-{i + 1}.jpg",
         "thumbUrl": "data:image/jpeg;base64,AA=="}
        for i in range(count)
    ]


def _blocks(count: int) -> list[dict[str, object]]:
    return [
        {"image_id": f"p{i + 1}", "title": f"Раздел {i + 1}",
         "text": f"Подробное описание преимущества номер {i + 1} для покупателя."}
        for i in range(count)
    ]


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_chess_layout_1_to_4_blocks_passes_repo_schema(count: int):
    document = build_paired_rich_content(_blocks(count), _images(count))
    assert isinstance(document["version"], float) and document["version"] == 0.3
    assert len(document["content"]) == 1
    showcase = document["content"][0]
    assert showcase["widgetName"] == "raShowcase" and showcase["type"] == "chess"
    assert len(showcase["blocks"]) == count
    for index, block in enumerate(showcase["blocks"]):
        assert block["img"]["src"] == block["img"]["srcMobile"] == _images(count)[index]["url"]
        assert block["reverse"] is (index % 2 == 1)
        assert block["title"]["items"][0] == {"type": "text", "content": f"Раздел {index + 1}"}
        assert block["text"]["items"][0]["type"] == "text"
    assert "raImageList" not in json.dumps(document, ensure_ascii=False)
    Draft7Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))).validate(document)
    # JSON round-trip keeps the exact normalized document.
    assert json.loads(json.dumps(document, ensure_ascii=False)) == document


def test_chess_blocks_are_sorted_by_image_order():
    blocks = [_blocks(2)[1], _blocks(2)[0]]
    document = build_paired_rich_content(blocks, _images(2))
    rendered = document["content"][0]["blocks"]
    assert [block["img"]["src"] for block in rendered] == [
        "https://ir.ozone.ru/s3/photo-1.jpg", "https://ir.ozone.ru/s3/photo-2.jpg"]
    assert rendered[0]["title"]["items"][0]["content"] == "Раздел 1"


def test_roll_fallback_and_text_layout_pass_repo_schema():
    roll = build_paired_rich_content(_blocks(2), _images(2), meta={"layout": "roll"})
    names = [widget["widgetName"] for widget in roll["content"]]
    assert names == ["raShowcase", "raTextBlock", "raTextBlock"]
    assert roll["content"][0]["type"] == "roll"
    validate = Draft7Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))
    validate.validate(roll)

    text = build_paired_rich_content(
        [{"title": "Описание", "text": "Товар подходит для ежедневного использования."}],
        [], meta={"layout": "text"})
    assert [widget["widgetName"] for widget in text["content"]] == ["raTextBlock"]
    assert text["version"] == 0.3
    validate.validate(text)


def test_layout_rejects_invalid_inputs():
    with pytest.raises(RichContentError):
        build_paired_rich_content(_blocks(1), [])
    with pytest.raises(RichContentError):
        build_paired_rich_content(_blocks(5), _images(4))
    with pytest.raises(RichContentError):
        build_paired_rich_content(_blocks(2), _images(2), meta={"layout": "unknown"})
    with pytest.raises(RichContentError):
        build_paired_rich_content([{"image_id": "p1", "title": "Тест", "text": "Описание товара"}],
                                  _images(1), meta={"layout": "text"})
    with pytest.raises(RichContentError):
        build_paired_rich_content([{"image_id": "p9", "title": "Тест", "text": "Описание товара"}],
                                  _images(1))
    with pytest.raises(RichContentError):
        build_paired_rich_content([
            {"title": "Первый", "text": "Описание товара номер один."},
            {"title": "Второй", "text": "Описание товара номер два."}], _images(1))


def test_string_version_fails_schema_and_normalize_converts_it():
    document = build_paired_rich_content(_blocks(1), _images(1))
    bad = {**document, "version": "0.3"}
    errors = list(Draft7Validator(json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))).iter_errors(bad))
    assert errors

    assert normalize.normalize_rich_version("0.3") == 0.3
    assert normalize.normalize_rich_version(" 0.2 ") == 0.2
    assert normalize.normalize_rich_version("legacy") == "legacy"
    raw = json.dumps(bad, ensure_ascii=False)
    normalized = json.loads(normalize.rich_content_to_json(raw))
    assert normalized["version"] == 0.3 and isinstance(normalized["version"], float)
    rich_service.validate_rich_schema(normalized)


def test_legacy_raimagelist_is_read_only_compatibility_not_generated():
    legacy = {"version": "0.3", "content": [
        {"widgetName": "raImageList", "images": ["https://cdn.ozon.ru/a.jpg"]},
        {"widgetName": "raTextBlock", "text": {"items": [{"type": "text", "content": "Текст"}]}},
    ]}
    serialized = normalize.rich_content_to_json(legacy)
    parsed = json.loads(serialized)
    assert parsed["version"] == 0.3
    assert parsed["content"][0]["widgetName"] == "raImageList"
    with pytest.raises(RichContentError):
        rich_service.validate_rich_schema(parsed)
