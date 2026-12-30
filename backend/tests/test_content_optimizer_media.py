"""content_optimizer 第 4 步：rich_content_ai / video_builder 单测。"""
from __future__ import annotations

import json

import pytest

from erp.modules.content_optimizer import rich_content_ai, service


def test_text_blocks_validate_and_preserve_items_structure():
    from erp.modules.content_optimizer import product_context
    raw = '```json\n[{"title":"Преимущества","text":"Плотный джут для дома"},{"title":"Материал","text":"Натуральный джут и хлопок"}]\n```'
    # Markdown fenced arrays are normalized by the model JSON parser used for structured output.
    parsed = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
    blocks = product_context.parse_text_rich_blocks(parsed, {"title": "Кровать", "description": "Джут"})
    assert len(blocks) == 2 and blocks[0]["title"] == "Преимущества"
    document = rich_content_ai.build_paired_rich_content(blocks, [], meta={"layout": "text"})
    assert document["version"] == 0.3 and len(document["content"]) == 2
    assert document["content"][0]["widgetName"] == "raTextBlock"
    assert document["content"][0]["title"]["items"][0]["content"] == "Преимущества"


def test_text_blocks_reject_image_sources_and_invalid_shapes():
    from erp.modules.content_optimizer import product_context
    for raw in ('{"title":"x"}', "[{ no json", ""):
        with pytest.raises(ValueError):
            product_context.parse_text_rich_blocks(json.loads(raw) if raw and raw.startswith(("[", "{")) and "no json" not in raw else raw, {})
    with pytest.raises(ValueError):
        product_context.parse_text_rich_blocks(
            [{"title": "Обзор", "text": "Удобная модель для дома", "source": "image"}],
            {"title": "Товар"})


def test_generate_rich_content_mock_ai_uses_chess_layout(monkeypatch):
    from erp.shared import ai_service
    monkeypatch.setattr(ai_service, "generate", lambda *a, **k: json.dumps(
        {"rich_blocks": [{"image_id": "p1", "title": "Каталог",
                          "text": "Овальная кровать для кошки из джута"}],
         "omitted": []}, ensure_ascii=False))
    rich = rich_content_ai.ai_generate_rich_content(
        "Кровать для кошки", "старое описание", [{"value": "джут"}], ["https://ir.ozone.ru/a.jpg"])
    assert rich and rich["version"] == 0.3
    assert rich["content"][0]["widgetName"] == "raShowcase"
    assert rich["content"][0]["type"] == "chess"
    assert rich["content"][0]["blocks"][0]["title"]["items"][0]["content"] == "Каталог"
    assert rich["content"][0]["blocks"][0]["img"]["src"] == "https://ir.ozone.ru/a.jpg"


def test_sync_rich_content_replaces_11254():
    attrs = [{"id": "85", "values": [{"value": "IKEA"}]},
             {"id": "11254", "values": [{"value": "old"}]}]
    out = rich_content_ai.sync_rich_content(attrs, {"version": "0.3", "content": []})
    target = [a for a in out if str(a["id"]) == "11254"][0]
    assert json.loads(target["values"][0]["value"])["version"] == "0.3"
    assert len(out) == 2  # 替换不新增


def test_product_images_extraction():
    info = {"primary_image": "https://cdn/a.jpg",
            "media_files": [{"url": "https://cdn/b.jpg"}, {"url": ""}, "bad"]}
    assert service._product_images(info) == ["https://cdn/a.jpg", "https://cdn/b.jpg"]
    assert service._product_images({}) == []


def test_video_builder_cover_fit():
    pytest.importorskip("PIL")
    from PIL import Image
    from erp.modules.content_optimizer.video_builder import _cover_fit
    img = Image.new("RGB", (400, 300), (10, 20, 30))
    fitted = _cover_fit(img, (100, 100))
    assert fitted.size == (100, 100)


def test_video_builder_preset_validation():
    from erp.modules.content_optimizer.video_builder import VideoBuildError, build_slideshow_video
    with pytest.raises(VideoBuildError):
        build_slideshow_video([])  # 无素材直接报错

def _sample_png(seed=0):
    import io
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (140, 180), (140, 100 + seed * 10, 25))
    ImageDraw.Draw(image).rectangle((20, 30, 75, 100), fill="white")
    with io.BytesIO() as buf:
        image.save(buf, "PNG")
        return buf.getvalue()


def test_reference_edits_use_configured_model_and_bytes(monkeypatch, db_session):
    import base64
    import io
    import json
    import urllib.error
    from types import SimpleNamespace
    import pytest
    from erp.capabilities.image_generation.port import image_generation_port
    from erp.capabilities import CapabilityError
    from erp.modules.media import ai_image

    reference, generated = _sample_png(), _sample_png(1)
    saved = []
    monkeypatch.setattr(ai_image.ai_config, "get_ai_config", lambda purpose: {
        "api_key": "fixture", "base_url": "https://images.example.test/v1", "model": "assigned-image-model"})
    monkeypatch.setattr(ai_image.service, "save_upload", lambda session, data, *a, **kw:
                        saved.append(data) or SimpleNamespace(id=19))
    monkeypatch.setattr(ai_image.service, "asset_dict", lambda _: {"url": "/api/media/files/fixture.png"})
    calls = []

    def request(req, **kw):
        calls.append(req.full_url)
        assert req.get_header("Content-type").startswith("multipart/form-data; boundary=")
        assert b'name="image"; filename="reference.png"' in req.data and reference in req.data
        assert b'name="model"\r\n\r\nassigned-image-model' in req.data
        return io.BytesIO(json.dumps({"data": [{"b64_json": base64.b64encode(generated).decode()}]}).encode())

    monkeypatch.setattr(ai_image.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=request))
    monkeypatch.setattr(ai_image.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected text-only fallback"))
    result = image_generation_port.generate(db_session, "Reference background", reference_image=reference)
    assert result["model"] == "assigned-image-model" and len(result["assets"]) == 1
    assert calls == ["https://images.example.test/v1/images/edits"] and saved == [generated]

    def rejected(req, **kw):
        calls.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 404, "no edits", {}, None)

    monkeypatch.setattr(ai_image.urllib.request, "build_opener", lambda *a: SimpleNamespace(open=rejected))
    with pytest.raises(CapabilityError, match="/images/edits"):
        image_generation_port.generate(db_session, "Reference background", reference_image=reference)
    assert calls == ["https://images.example.test/v1/images/edits"] * 2


def test_ai_gallery_counts_distinct_images_and_never_replaces_original(monkeypatch, db_session):
    from erp.modules.content_optimizer import media_plan
    original = "https://ir.example.test/primary.png"
    raw = {original: _sample_png()}
    observed = []
    writes = []
    monkeypatch.setattr(media_plan.storage, "has_public_hosting", lambda: True)
    monkeypatch.setattr(media_plan.storage, "fetch_image_bytes", raw.get)
    monkeypatch.setattr(media_plan.storage, "save_image", lambda img, ext:
                        writes.append(img) or f"https://files.example.test/v{len(writes)}.jpg")

    def generate(session, prompt, *, count, size, reference_image):
        assert reference_image == raw[original]
        observed.append(count)
        urls = [original]  # An exact visual duplicate in each result must stay out of the gallery.
        for _ in range(count - 1):
            url = f"/uploads/test-{len(raw)}.png"
            raw[url] = _sample_png(len(raw))
            urls.append(url)
        return {"assets": [{"url": url} for url in urls], "model": "images"}

    monkeypatch.setattr(media_plan.image_generation_port, "generate", generate)
    monkeypatch.setattr(media_plan.image_process_port, "process", lambda data, opts, **kw: data)
    plan = media_plan.image_status({"completeImageSet": True}, 1)
    result = media_plan.prepare_images(db_session, plan, [original])
    assert observed == [4, 3] and len(result) == 5 and len(writes) == 5
    assert original not in result and plan["generatedCount"] == 5 and plan["status"] == "generated"
    assert media_plan.image_status({"completeImageSet": True}, 0)["status"] == "skipped"
    assert media_plan.image_status({"completeImageSet": True}, 4)["status"] == "skipped"


@pytest.mark.parametrize("image_count", [1, 7, 8])
def test_single_original_real_mp4(monkeypatch, tmp_path, image_count):
    import json
    import shutil
    import subprocess
    import pytest
    from erp.modules.content_optimizer import video_builder
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg and ffprobe are required")
    monkeypatch.setattr(video_builder.storage, "fetch_image_bytes", lambda _url: _sample_png())
    path = tmp_path / "video.mp4"
    path.write_bytes(video_builder.build_slideshow_video([f"https://ir.example.test/{i}.png" for i in range(image_count)], duration=5))
    result = json.loads(subprocess.check_output([ffprobe, "-v", "error", "-show_streams", "-of", "json", str(path)]))
    (track,) = result["streams"]
    assert (track["codec_name"], track["width"], track["height"], track["pix_fmt"]) == ("h264", 720, 1280, "yuv420p")
    assert track["avg_frame_rate"] == "24/1" and float(track["duration"]) == 5


def test_confirm_content_separately_for_cdn_migration_video_and_rich():
    from erp.modules.content_optimizer import media_plan
    new_img = "https://uploads.example.test/new.jpg"
    clip = "https://uploads.example.test/clip.mp4"
    state = {"images": {"status": "submitted", "beforeSubmitCount": 1, "submittedUrls": [new_img]},
             "video": {"status": "submitted", "submittedUrl": clip},
             "richContent": {"status": "submitted", "digest": media_plan.rich_digest('{"content":[],"version":0.3}')}}
    snapshot = {"attributes": [{"id": 11254, "values": [{"value": '{ "version": 0.3, "content": [] }'}]}],
                "complex_attributes": [{"id": 21845, "values": [{"value": clip}]}]}
    media_plan.observe(state, {"images": ["https://ir.example.test/1.jpg", "https://ir.example.test/2.jpg"]}, snapshot)
    assert state["images"]["status"] == "count_observed" and state["images"]["verifiedCount"] == 0
    assert state["video"]["status"] == "pending_readback" and state["video"]["verifiedPlacements"] == [21845]
    assert state["richContent"]["status"] == "verified"
    snapshot["complex_attributes"].append({"id": 21841, "complex_id": 100001, "values": [{"value": clip}]})
    media_plan.observe(state, {"images": ["https://ir.example.test/1.jpg", new_img]}, snapshot)
    assert state["video"]["status"] == "verified" and state["images"]["status"] == "verified"


def _unique_png(index: int) -> bytes:
    import io
    from PIL import Image, ImageDraw
    image = Image.new("RGB", (140, 180), ((index * 37) % 256, (index * 53 + 20) % 256,
                                         (index * 71 + 40) % 256))
    ImageDraw.Draw(image).rectangle((20, 30, 75, 100), fill=(255 - index % 200, 80, 20))
    with io.BytesIO() as buf:
        image.save(buf, "PNG")
        return buf.getvalue()


def test_default_template_zero_applies_zoom_and_production_normal(monkeypatch, db_session):
    from erp.modules.content_optimizer import media_plan

    originals = [f"https://ir.example.test/{i}.png" for i in range(4)]
    raws = {url: _unique_png(i + 1) for i, url in enumerate(originals)}
    calls = []
    saved: dict[str, bytes] = {}
    captured: list[dict] = []
    monkeypatch.setattr(media_plan.storage, "has_public_hosting", lambda: True)
    monkeypatch.setattr(media_plan.storage, "fetch_image_bytes", lambda url: raws.get(url))
    def save_image(data, ext):
        url = f"https://files.example.test/out-{len(saved)}.jpg"
        saved[url] = data
        return url

    monkeypatch.setattr(media_plan.storage, "save_image", save_image)
    monkeypatch.setattr(media_plan.image_process_port, "process",
                        lambda data, opts, **kw: (captured.append(dict(opts)) or calls.append(1)
                                                  or _unique_png(20 + len(calls))))

    opts, name = media_plan.template_options(db_session, 0)
    assert opts["enableZoom"] is True and opts["zoomScale"] == 1.08 and name == "系统默认模板"
    plan = {"status": "planned", "mode": "retouch", "targetCount": media_plan.IMAGE_TARGET}
    result = media_plan.prepare_images(db_session, plan, originals, template_id=0)
    assert len(result) == 4 and len(captured) == 4, plan
    assert all(o["enableZoom"] is True and o["zoomScale"] == 1.08 for o in captured)
    assert all(o["outputFormat"] == "jpeg" and o["minimumRenderLongSide"] == 1000 for o in captured)
    assert plan["normal"]["outputFormat"] == "jpeg" and plan["templateId"] == 0
    assert plan["status"] == "generated" and plan["generatedCount"] == 4
    assert len(plan["templateConfigHash"]) == 64


def test_complete_image_set_template_is_carried_into_prepare(monkeypatch, db_session):
    from erp.modules.content_optimizer import media_plan
    from erp.modules.media.models import WatermarkTemplate

    row = WatermarkTemplate(name="自定义模板", config={"enableZoom": True, "zoomScale": 1.2})
    db_session.add(row)
    db_session.commit()
    plan = media_plan.image_status({"completeImageSet": True, "optimizeImages": True, "retouchTemplateId": row.id}, 1)
    assert plan["status"] == "planned" and plan["templateId"] == row.id and plan["mode"] == "ai_set"

    originals = ["https://ir.example.test/0.png"]
    raws = {originals[0]: _unique_png(1)}
    for i in range(7):
        raws[f"https://files.example.test/gen-{i}.png"] = _unique_png(100 + i)
    calls = []
    saved: dict[str, bytes] = {}
    captured: list[dict] = []
    monkeypatch.setattr(media_plan.storage, "has_public_hosting", lambda: True)
    monkeypatch.setattr(media_plan.storage, "fetch_image_bytes", lambda url: raws.get(url))
    def save_image(data, ext):
        url = f"https://files.example.test/out-{len(saved)}.jpg"
        saved[url] = data
        return url

    monkeypatch.setattr(media_plan.storage, "save_image", save_image)
    monkeypatch.setattr(media_plan.image_process_port, "process",
                        lambda data, opts, **kw: (captured.append(dict(opts)) or calls.append(1)
                                                  or _unique_png(30 + len(calls))))
    monkeypatch.setattr(media_plan.image_generation_port, "generate", lambda session, prompt, *, count, **kw: {
        "assets": [{"url": f"https://files.example.test/gen-{len(captured) + i}.png"} for i in range(count)],
        "model": "fixture"})
    result = media_plan.prepare_images(db_session, plan, originals, template_id=0)
    assert len(result) == 7 and captured and captured[0]["zoomScale"] == 1.2, plan
    assert plan["templateId"] == row.id and plan["template"] == "自定义模板"
    assert plan["editRequests"] == 2 and plan["requestedCount"] == 7
    assert plan["status"] == "generated" and plan["generatedCount"] == 7


def test_watermark_and_border_assets_fail_loudly_without_silent_skip(monkeypatch, db_session):
    from PIL import Image
    from erp.modules.media import image_engine
    from erp.modules.content_optimizer import media_plan
    from erp.modules.media.models import WatermarkTemplate

    raw = _sample_png(2)
    blank = image_engine.process_image_bytes(raw, {"enableZoom": False, "outputFormat": "jpeg"})
    with pytest.raises(image_engine.ImageEngineError, match="Logo"):
        image_engine.process_image_bytes(raw, {
            "enableWatermark": True, "watermarkType": "image", "outputFormat": "jpeg"}, logo_asset=b"broken")
    with pytest.raises(image_engine.ImageEngineError, match="Logo"):
        image_engine.process_image_bytes(raw, {
            "enableWatermark": True, "watermarkType": "image", "outputFormat": "jpeg"})
    with pytest.raises(image_engine.ImageEngineError, match="文本水印"):
        image_engine.process_image_bytes(raw, {
            "enableWatermark": True, "watermarkType": "text", "textWatermark": "  ", "outputFormat": "jpeg"})
    with pytest.raises(image_engine.ImageEngineError, match="边框"):
        image_engine.process_image_bytes(raw, {
            "enableBorder": True, "customBorderUrl": "https://cdn.example/border.png", "outputFormat": "jpeg"},
            border_asset=b"broken")

    # Valid assets change the output, and zoom actually changes large-image dimensions.
    logo = Image.new("RGBA", (40, 20), (255, 255, 255, 255))
    import io
    out = io.BytesIO(); logo.save(out, "PNG")
    watermark = image_engine.process_image_bytes(raw, {
        "enableWatermark": True, "watermarkType": "text", "textWatermark": "TEST",
        "watermarkOptions": {"opacity": 1, "position": "center", "fontColor": "#000000",
                             "fontSize": 30},
        "outputFormat": "jpeg"})
    assert watermark != blank
    big = Image.new("RGB", (1200, 900), (120, 120, 120))
    buf = io.BytesIO(); big.save(buf, "PNG")
    zoomed = image_engine.process_image_bytes(buf.getvalue(), {
        "enableZoom": True, "zoomScale": 1.08, "outputFormat": "jpeg"})
    plain = image_engine.process_image_bytes(buf.getvalue(), {"outputFormat": "jpeg"})
    assert Image.open(io.BytesIO(zoomed)).size == (1296, 972)
    assert Image.open(io.BytesIO(plain)).size == (1200, 900)

    # Template precheck errors are explicit and do not raise out of prepare_images.
    bad = WatermarkTemplate(name="坏Logo模板", config={
        "enableWatermark": True, "watermarkType": "image",
        "imageWatermarkUrl": "https://cdn.example/broken-logo.png"})
    db_session.add(bad); db_session.commit()
    monkeypatch.setattr(media_plan.storage, "has_public_hosting", lambda: True)
    monkeypatch.setattr(media_plan.storage, "fetch_image_bytes", lambda url: b"corrupt")
    plan = {"status": "planned", "mode": "retouch", "targetCount": media_plan.IMAGE_TARGET}
    assert media_plan.prepare_images(db_session, plan, ["https://ir.example.test/1.png"], template_id=bad.id) == []
    assert plan["status"] == "failed" and "水印 Logo" in plan["message"]
    with pytest.raises(ValueError, match="水印 Logo"):
        media_plan._template_assets({"enableWatermark": True, "watermarkType": "image",
                                     "imageWatermarkUrl": "https://cdn.example/broken-logo.png"})
    with pytest.raises(ValueError, match="文本水印"):
        media_plan._template_assets({"enableWatermark": True, "watermarkType": "text", "textWatermark": ""})
    with pytest.raises(ValueError, match="边框素材"):
        media_plan._template_assets({"enableBorder": True, "customBorderUrl": "https://cdn.example/b.png"})
    with pytest.raises(ValueError, match="Logo"):
        media_plan._template_assets({"enableWatermark": True, "watermarkType": "image"})


def test_observe_rich_content_semantics_marks_platform_normalized_never_verified():
    from erp.modules.content_optimizer import media_plan, rich_content_ai

    document = rich_content_ai.build_paired_rich_content(
        [{"image_id": "p1", "title": "Обзор", "text": "Удобная модель для ежедневного использования."}],
        [{"image_id": "p1", "url": "https://ir.ozone.ru/s3/a.jpg"}])
    state = {"richContent": {"status": "submitted", "digest": media_plan.rich_digest(document),
                             "semantics": media_plan.rich_semantics(document)}}
    normalized = {**document, "extraDefault": True}
    snapshot = {"attributes": [{"id": 11254, "values": [
        {"value": json.dumps(normalized, ensure_ascii=False)}]}]}
    media_plan.observe(state, {}, snapshot)
    assert state["richContent"]["status"] == "platform_normalized"
    assert "待人工核对" in state["richContent"]["message"]
    assert "不会自动重提" in state["richContent"]["message"]

    state2 = {"richContent": {"status": "submitted", "digest": "different",
                              "semantics": media_plan.rich_semantics(document)}}
    changed = {**document, "content": [{"widgetName": "raTextBlock", "text": {
        "items": [{"type": "text", "content": "Совсем другой текст."}]}}]}
    snapshot2 = {"attributes": [{"id": 11254, "values": [
        {"value": json.dumps(changed, ensure_ascii=False)}]}]}
    media_plan.observe(state2, {}, snapshot2)
    assert state2["richContent"]["status"] == "pending_readback"


def test_preview_route_uses_same_production_pipeline_and_reports_asset_errors(api_client):
    from erp.modules.media import image_engine

    raw = _sample_png(5)
    config = {
        "enableZoom": True, "zoomScale": 1.08,
        "enableWatermark": True, "watermarkType": "text", "textWatermark": "TEST",
        "watermarkOptions": {"opacity": 1, "position": "center", "fontColor": "#000000",
                             "fontSize": 24},
        "outputFormat": "webp", "minimumRenderLongSide": 200,
    }
    expected = image_engine.process_image_bytes(raw, image_engine.production_config(config))
    response = api_client.post(
        "/api/media/image-engine/preview",
        files={"file": ("source.png", raw, "image/png")},
        data={"config_json": json.dumps(config)},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("image/jpeg")
    assert response.content == expected

    bad = api_client.post(
        "/api/media/image-engine/preview",
        files={"file": ("source.png", raw, "image/png"),
               "logo_file": ("logo.png", b"corrupt", "image/png")},
        data={"config_json": json.dumps({"enableWatermark": True, "watermarkType": "image"})},
    )
    assert bad.status_code == 422 and "Logo" in bad.json()["detail"]
    empty = api_client.post(
        "/api/media/image-engine/preview",
        files={"file": ("source.png", raw, "image/png")},
        data={"config_json": json.dumps({"enableWatermark": True, "watermarkType": "text",
                                         "textWatermark": ""})},
    )
    assert empty.status_code == 422 and "文本水印" in empty.json()["detail"]
    border = api_client.post(
        "/api/media/image-engine/preview",
        files={"file": ("source.png", raw, "image/png"),
               "border_file": ("border.png", b"corrupt", "image/png")},
        data={"config_json": json.dumps({"enableBorder": True})},
    )
    assert border.status_code == 422 and "边框" in border.json()["detail"]
