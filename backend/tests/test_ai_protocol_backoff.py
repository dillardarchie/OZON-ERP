"""AI protocol backoff, per-purpose/provider gates, cooldown and image/video gates."""
from __future__ import annotations

import io
import json
import threading
import time
import urllib.error
from urllib.error import HTTPError, URLError

import pytest

from erp.capabilities.image_process.port import image_process_port
from erp.modules.content_optimizer import video_builder
from erp.modules.media import ai_image
from erp.shared import ai_protocol, ai_service, concurrency


def _cfg():
    return {"api_key": "fixture-key", "base_url": "https://relay.example/v1",
            "model": "fixture-model", "provider": "relay", "api_protocol": "chat_completions"}


def _ok_body(text='{"ok":true}'):
    return json.dumps({"model": "m", "choices": [{"message": {"content": text}}]}).encode()


def test_complete_429_uses_retry_after_and_callback(monkeypatch):
    calls = []
    events = []
    results = [
        HTTPError("https://relay.example/v1/chat/completions", 429, "rate limited",
                  {"Retry-After": "0.2"}, io.BytesIO(b'{"error":"slow down"}')),
        _ok_body(),
    ]

    def fake_open(req, timeout):
        calls.append(req.full_url)
        item = results.pop(0)
        if isinstance(item, Exception):
            raise item
        return io.BytesIO(item)

    sleeps: list[float] = []
    monkeypatch.setattr(ai_protocol, "_open", fake_open)
    monkeypatch.setattr(ai_protocol.time, "sleep", lambda delay: sleeps.append(delay))
    result = ai_protocol.complete(
        _cfg(), [{"role": "user", "content": "x"}], retries=1,
        on_rate_limit=lambda code, retry_after: events.append((code, retry_after)),
    )
    assert result.text == '{"ok":true}'
    assert len(calls) == 2
    assert events == [(429, 0.2)]
    assert len(sleeps) == 1 and 0.2 <= sleeps[0] <= 0.22


def test_complete_503_backoff_is_bounded_and_timeout_never_retries(monkeypatch):
    calls = []
    sleeps: list[float] = []

    def fake_open(req, timeout):
        calls.append(req.full_url)
        raise HTTPError(req.full_url, 503, "unavailable", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(ai_protocol, "_open", fake_open)
    monkeypatch.setattr(ai_protocol.time, "sleep", lambda delay: sleeps.append(delay))
    with pytest.raises(RuntimeError, match="HTTP 503"):
        ai_protocol.complete(_cfg(), [{"role": "user", "content": "x"}], retries=1)
    assert len(calls) == 2
    assert len(sleeps) == 1 and 0 <= sleeps[0] <= 8.0

    calls.clear()
    sleeps.clear()

    def timeout_open(req, timeout):
        calls.append(req.full_url)
        raise TimeoutError("timed out")

    monkeypatch.setattr(ai_protocol, "_open", timeout_open)
    with pytest.raises(RuntimeError, match="未自动重试"):
        ai_protocol.complete(_cfg(), [{"role": "user", "content": "x"}], retries=3)
    assert len(calls) == 1 and sleeps == []


def test_complete_urlerror_timeout_not_retried(monkeypatch):
    calls = []
    monkeypatch.setattr(ai_protocol.time, "sleep", lambda delay: None)

    def fake_open(req, timeout):
        calls.append(req.full_url)
        raise URLError(TimeoutError("socket timeout"))

    monkeypatch.setattr(ai_protocol, "_open", fake_open)
    with pytest.raises(RuntimeError, match="未自动重试"):
        ai_protocol.complete(_cfg(), [{"role": "user", "content": "x"}], retries=2)
    assert len(calls) == 1


def test_ai_service_gates_text_provider_and_vision_peaks(monkeypatch):
    monkeypatch.setenv("AI_TEXT_CONCURRENCY", "2")
    monkeypatch.setenv("AI_VISION_CONCURRENCY", "1")
    monkeypatch.setenv("AI_PROVIDER_CONCURRENCY", "3")
    concurrency.reset_concurrency_state()
    active = {"text": 0, "text_peak": 0, "vision": 0, "vision_peak": 0}
    lock = threading.Lock()

    def fake_complete(cfg, messages, **kwargs):
        purpose = "vision" if kwargs.get("timeout") == 1 else "text"
        with lock:
            active[purpose] += 1
            active[f"{purpose}_peak"] = max(active[f"{purpose}_peak"], active[purpose])
        time.sleep(0.06)
        with lock:
            active[purpose] -= 1
        return ai_protocol.TextResult("ok", "m", "chat_completions", {})

    monkeypatch.setattr(ai_service, "complete", fake_complete)
    monkeypatch.setattr(ai_service, "get_ai_config", lambda purpose: _cfg())
    ai_service.reset_ai_rate_limit_state()

    def run(purpose: str):
        params = {"purpose": purpose}
        if purpose == "vision":
            params["timeout"] = 1
        ai_service.generate("translate", "text", params)

    threads = [threading.Thread(target=run, args=("text",)) for _ in range(5)]
    threads += [threading.Thread(target=run, args=("vision",)) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert active["text_peak"] <= 2 and active["text_peak"] >= 2
    assert active["vision_peak"] == 1
    stats = concurrency.gate_stats()
    assert stats["named"]["ai_text"]["in_use"] == 0
    assert stats["named"]["ai_vision"]["in_use"] == 0
    assert stats["keyed"]["ai_provider"]["relay"]["peak"] <= 3
    concurrency.reset_concurrency_state()


def test_ai_consecutive_429_triggers_short_provider_cooldown(monkeypatch):
    monkeypatch.setenv("AI_RATE_LIMIT_429_THRESHOLD", "2")
    monkeypatch.setenv("AI_RATE_LIMIT_WINDOW_SECONDS", "60")
    monkeypatch.setenv("AI_RATE_LIMIT_COOLDOWN_SECONDS", "5")
    ai_service.reset_ai_rate_limit_state()
    now = time.monotonic()
    ai_service._note_ai_rate_limit("relay", now=now)
    assert ai_service._cooldown_remaining("relay") <= 0
    ai_service._note_ai_rate_limit("relay", now=now + 0.01)
    assert ai_service._cooldown_remaining("relay") > 0

    sleeps: list[float] = []
    calls = []
    monkeypatch.setattr(ai_service.time, "sleep", lambda delay: sleeps.append(delay))
    monkeypatch.setattr(ai_service, "get_ai_config", lambda purpose: _cfg())
    monkeypatch.setattr(
        ai_service, "complete",
        lambda cfg, messages, **kwargs: calls.append(kwargs) or ai_protocol.TextResult(
            "ok", "m", "chat_completions", {}
        ),
    )
    ai_service.generate("translate", "text", {"purpose": "text"})
    assert calls and len(sleeps) == 1 and sleeps[0] > 0
    ai_service.reset_ai_rate_limit_state()


def test_ai_image_gate_and_only_429_retries_once(monkeypatch):
    monkeypatch.setenv("AI_IMAGE_CONCURRENCY", "2")
    concurrency.reset_concurrency_state()
    monkeypatch.setattr(ai_image.ai_config, "get_ai_config", lambda purpose: {
        "api_key": "key", "base_url": "https://img.example/v1", "model": "img-model", "provider": "relay",
    })
    saved = []
    monkeypatch.setattr(
        ai_image.service, "save_upload",
        lambda session, data, filename, **kw: saved.append(filename) or type("Asset", (), {"id": 1})(),
    )
    monkeypatch.setattr(ai_image.service, "asset_dict", lambda asset: {"id": 1, "url": "https://cdn.example/1.png"})
    sleeps: list[float] = []
    real_sleep = time.sleep
    monkeypatch.setattr(ai_image.time, "sleep", lambda delay: sleeps.append(delay))
    calls = []

    def once_429_then_ok(request, timeout, *, no_redirect, limit):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 429, "rate limited", {"Retry-After": "0.05"}, io.BytesIO(b"{}"))
        return json.dumps({"data": [{"b64_json": "aGVsbG8="}]}).encode()

    class _Session:
        def flush(self):
            return None

    monkeypatch.setattr(ai_image, "_perform_request", once_429_then_ok)
    assets, model = ai_image.generate_images(_Session(), "prompt", count=1)
    assert len(calls) == 2 and len(sleeps) == 1 and sleeps[0] >= 0.05
    assert len(assets) == 1 and model == "img-model"

    calls.clear()
    sleeps.clear()

    def always_429(request, timeout, *, no_redirect, limit):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 429, "rate limited", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(ai_image, "_perform_request", always_429)
    with pytest.raises(ai_image.AIImageError, match="HTTP 429"):
        ai_image.generate_images(_Session(), "prompt", count=1)
    assert len(calls) == 2 and len(sleeps) == 1

    calls.clear()
    sleeps.clear()

    def timeout_once(request, timeout, *, no_redirect, limit):
        calls.append(request.full_url)
        raise TimeoutError("timeout")

    monkeypatch.setattr(ai_image, "_perform_request", timeout_once)
    with pytest.raises(ai_image.AIImageError, match="连接失败或超时"):
        ai_image.generate_images(_Session(), "prompt", count=1)
    assert len(calls) == 1 and sleeps == []

    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def slow(request, timeout, *, no_redirect, limit):
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        real_sleep(0.05)
        with lock:
            active["now"] -= 1
        return json.dumps({"data": [{"b64_json": "aGVsbG8="}]}).encode()

    monkeypatch.setattr(ai_image, "_perform_request", slow)
    threads = [
        threading.Thread(target=ai_image.generate_images, args=(_Session(), "prompt"))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert active["peak"] <= 2 and active["peak"] >= 2
    assert concurrency.gate_stats()["named"]["ai_image"]["in_use"] == 0
    concurrency.reset_concurrency_state()


def test_local_image_process_and_video_gates(monkeypatch):
    monkeypatch.setenv("IMAGE_PROCESS_CONCURRENCY", "2")
    monkeypatch.setenv("VIDEO_BUILD_CONCURRENCY", "1")
    concurrency.reset_concurrency_state()
    from erp.modules.media import image_engine

    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def slow_process(data, config, **kwargs):
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.05)
        with lock:
            active["now"] -= 1
        return b"processed"

    monkeypatch.setattr(image_engine, "process_image_bytes", slow_process)
    threads = [
        threading.Thread(target=image_process_port.process, args=(b"raw", {}))
        for _ in range(4)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert active["peak"] <= 2 and active["peak"] >= 2

    video_active = {"now": 0, "peak": 0}

    def slow_video(image_urls, **kwargs):
        with lock:
            video_active["now"] += 1
            video_active["peak"] = max(video_active["peak"], video_active["now"])
        time.sleep(0.05)
        with lock:
            video_active["now"] -= 1
        return b"mp4"

    monkeypatch.setattr(video_builder, "_build_slideshow_video_locked", slow_video)
    threads = [
        threading.Thread(target=video_builder.build_slideshow_video, args=(["https://cdn.example/1.jpg"],))
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert video_active["peak"] == 1
    assert concurrency.gate_stats()["named"]["video"]["in_use"] == 0
    concurrency.reset_concurrency_state()
