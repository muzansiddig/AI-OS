"""M7/M8 Frontend asset & Gateway API contract verification tests."""

from __future__ import annotations

import sys
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from fastapi.routing import APIRoute

from app.main import STATIC_DIR, app


def test_web_console_assets_exist_and_target_real_backend_routes():
    index_html = STATIC_DIR / "index.html"
    app_js = STATIC_DIR / "app.js"
    styles_css = STATIC_DIR / "styles.css"
    assert index_html.is_file()
    assert app_js.is_file()
    assert styles_css.is_file()

    js_source = app_js.read_text(encoding="utf-8")
    # Every backend endpoint invoked by the Web Console must exist on the FastAPI app
    route_paths = {r.path for r in app.routes if isinstance(r, APIRoute)}
    required_routes = {
        "/",
        "/ui",
        "/health",
        "/ready",
        "/security/status",
        "/chat",
        "/sessions",
        "/sessions/{session_id}/messages",
        "/sessions/{session_id}",
        "/tasks",
        "/tasks/{task_id}",
        "/tasks/{task_id}/approve",
        "/tasks/{task_id}/cancel",
        "/services",
        "/services/health",
        "/tools",
        "/memory",
        "/artifacts",
        "/audit",
        "/self-improvement",
    }
    missing = required_routes - route_paths
    assert not missing, f"Missing Gateway routes: {missing}"

    # Verify UI calls genuine API endpoints and contains no hardcoded fake/demo replies
    for endpoint in ["/security/status", "/sessions", "/services", "/services/health", "/tasks", "/artifacts", "/memory", "/chat"]:
        assert endpoint in js_source
    assert "محاكاة التشغيل" not in js_source
    assert "demo_response" not in js_source.lower()
