"""Phase 6 tests: Vision & OCR Fallback ONLY when Accessibility Tree / DOM is insufficient."""

from __future__ import annotations

import http.server
import socketserver
import threading
from pathlib import Path

import pytest

from app.computer_use.perception import VisionAccessibilityFallback
from app.computer_use.research import InternetIntelligenceExtractor


def test_phase6_skips_ocr_when_accessibility_tree_sufficient_and_uses_ocr_on_canvas(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter

    html_accessible = """<!doctype html><html><head><title>Accessible Recruiter</title></head><body>
    <h1>Northern Accessible Staffing</h1>
    <p>We recruit software engineers across Toronto, Ottawa, and Montreal.</p>
    <a href="/contact">Contact Us</a>
    </body></html>"""

    html_canvas_only = """<!doctype html><html><head><title>Canvas Recruiter</title></head><body>
    <canvas id="card" width="760" height="320" style="border:1px solid #222; background:#ffffff;"></canvas>
    <script>
      const c = document.getElementById('card');
      const ctx = c.getContext('2d');
      ctx.fillStyle = '#ffffff';
      ctx.fillRect(0, 0, c.width, c.height);
      ctx.fillStyle = '#111111';
      ctx.font = 'bold 28px Arial';
      ctx.fillText('Maple Canvas Recruiting', 32, 60);
      ctx.font = '24px Arial';
      ctx.fillText('City: Toronto', 32, 115);
      ctx.fillText('Email: hello@maplecanvas.ca', 32, 165);
      ctx.fillText('Phone: 416-555-0199', 32, 215);
      ctx.strokeStyle = '#111111';
      ctx.strokeRect(32, 245, 190, 48);
      ctx.fillText('Contact', 68, 278);
    </script>
    </body></html>"""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/robots.txt":
                body, ctype = "User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/canvas":
                body, ctype = html_canvas_only, "text/html"
            else:
                body, ctype = html_accessible, "text/html"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body.encode("utf-8"))

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    fallback = VisionAccessibilityFallback()
    ext = InternetIntelligenceExtractor()
    browser = PlaywrightBrowserAdapter(
        browser_kind="chrome",
        headless=True,
        workspace_root=tmp_path,
        isolated_profile_id="phase6_vision_profile",
        read_only_research=True,
        respect_robots_txt=True,
        allow_local_fixture=True,
    )

    try:
        browser.start()

        # Case 1: Accessible DOM/AX tree -> MUST NOT invoke OCR
        browser.navigate(f"{base}/")
        res_ax = fallback.extract_page_with_vision_fallback(
            browser,
            target_query="Contact Us",
        )
        assert res_ax["fallback_used"] is False
        assert res_ax["mode"] == "accessibility_and_dom"
        assert res_ax["ocr_box_count"] == 0
        assert res_ax["trusted"] is False

        # Case 2: Canvas-only page where DOM & AX tree have no text -> MUST invoke RapidOCR fallback
        browser.navigate(f"{base}/canvas")
        res_canvas = fallback.extract_page_with_vision_fallback(
            browser,
            target_query="Contact",
            allow_vlm=False,
        )
        assert res_canvas["fallback_used"] is True
        assert res_canvas["mode"] == "ocr_fallback"
        assert res_canvas["ocr_box_count"] >= 3
        assert res_canvas["trusted"] is False
        assert len(res_canvas["grounding_candidates"]) >= 1
        assert res_canvas["grounding_candidates"][0]["method"] == "visual_ocr"

        rec = ext.extract_contact_record(
            company_name="Maple Canvas Recruiting",
            official_website=f"{base}/canvas",
            pages=[res_canvas],
        )
        assert "Toronto" in rec.locations
        assert "hello@maplecanvas.ca" in rec.emails
        assert "+1-416-555-0199" in rec.phones
        assert rec.field_sources["email"] == f"{base}/canvas"
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()
