"""Verification Suite for Cloud LLM Fallback Reliability & Dashboard UI Quality Contracts (100% offline)."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import app.services.client as client_mod
from app.config import settings
from app.services.client import Client


def _drive_coro_sync(coro):
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine suspended unexpectedly in synchronous test double")


def test_cloud_llm_openai_compatible_and_gemini_auto_detection(monkeypatch: pytest.MonkeyPatch):
    # 1. Gemini key auto-selects Google's OpenAI-compatible endpoint & gemini-2.5-flash
    monkeypatch.delenv("AI_OS_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AI_OS_LLM_BASE_URL", raising=False)
    monkeypatch.delenv("AI_OS_LLM_MODEL", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFakeGeminiTestKey1234567890")
    settings.reload()
    try:
        assert settings.llm_api_key == "AIzaFakeGeminiTestKey1234567890"
        assert "generativelanguage.googleapis.com" in settings.llm_base_url
        assert settings.llm_model == "gemini-3.5-flash-lite"

        captured: dict[str, Any] = {}

        class _FakeResp:
            status_code = 200

            def json(self):
                return {
                    "model": "gemini-3.5-flash-lite",
                    "choices": [{"message": {"content": "Hello from cloud LLM!"}}],
                    "usage": {"prompt_tokens": 14, "completion_tokens": 6},
                }

        class _FakeAsyncHttp:
            is_closed = False

            async def post(self, url, json=None, headers=None, timeout=None):
                captured["url"] = url
                captured["json"] = json
                captured["headers"] = headers
                return _FakeResp()

        async def _sync_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr(client_mod.asyncio, "to_thread", _sync_to_thread)
        cli = Client()
        cli._client = _FakeAsyncHttp()  # type: ignore[assignment]

        out = _drive_coro_sync(cli.direct_ollama_chat("Hi there"))
        assert out["success"] is True
        assert out["response"] == "Hello from cloud LLM!"
        assert out["prompt_tokens"] == 14
        assert out["completion_tokens"] == 6
        assert captured["url"].endswith("/chat/completions")
        assert captured["headers"]["Authorization"] == "Bearer AIzaFakeGeminiTestKey1234567890"

        # Health probe reports cloud readiness WITHOUT leaking the API key!
        health = _drive_coro_sync(cli.check_ollama_health())
        assert health["connected"] is True
        assert health["provider"] == "cloud_openai_compatible"
        assert "AIzaFakeGeminiTestKey1234567890" not in str(health)
    finally:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        settings.reload()


def test_dashboard_html_js_css_zero_missing_ids_zero_alerts_and_readiness_guards():
    static_dir = GATEWAY_DIR / "app" / "static"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    css = (static_dir / "styles.css").read_text(encoding="utf-8")

    # Zero blocking alert() dialogs in production UI
    assert "alert(" not in js

    # Key reliability & UX helpers present
    for required_symbol in ("loadPublicReadiness", "safeRun", "requireConnected", "showNotice", "disconnect"):
        assert required_symbol in js, f"Missing '{required_symbol}' in app.js"

    # Every static el("someId") referenced in app.js MUST exist in index.html
    html_ids = set(re.findall(r'id="([^"]+)"', html))
    js_static_ids = set(re.findall(r'el\("([A-Za-z0-9_-]+)"\)', js))
    missing = js_static_ids - html_ids
    assert missing == set(), f"app.js references DOM IDs missing from index.html: {sorted(missing)}"

    # Key topbar badges, notice banner, and permanent Desktop E-Stop exist in HTML & CSS
    for req_id in ("sandboxBadge", "llmBadge", "rssBadge", "disconnectBtn", "statusBanner", "desktopEStopBtn", "desktopTabEStopBtn"):
        assert req_id in html_ids
    assert ".status-banner" in css
    assert "white-space: nowrap" in css
