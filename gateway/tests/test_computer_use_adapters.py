"""Milestone 3 tests: Real Windows Input, Window Manager, UIA, OS Control, and Playwright/CDP Browser Adapters."""

from __future__ import annotations

import http.server
import platform
import socketserver
import threading
import time
from pathlib import Path

import pytest

from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter
from app.computer_use.adapters.composite_backend import CompositeComputerUseBackend
from app.computer_use.adapters.os_windows import OSAuthorizationError, WindowsOSAdapter
from app.computer_use.adapters.windows_input import WindowsInputAdapter, is_interactive_desktop_unlocked
from app.computer_use.adapters.windows_uia import WindowsUIAAdapter
from app.computer_use.adapters.windows_windows import WindowsWindowAdapter
from app.desktop.backend import DesktopInputCancelledError
from app.security.url_validator import URLSecurityError
from app.security.workspace_jail import WorkspaceViolation

_FIXTURE_HTML = """<!doctype html>
<html>
<head><title>AI-OS Browser Fixture</title></head>
<body>
  <h1>Control Fixture</h1>
  <form id="demoForm">
    <input id="companyName" name="company" type="text" placeholder="Company Name" />
    <input id="secretPwd" name="password" type="password" placeholder="Password" />
    <input id="fileUpload" type="file" />
    <button id="submitBtn" type="button" onclick="document.getElementById('status').innerText = 'Saved: ' + document.getElementById('companyName').value;">Apply Form</button>
  </form>
  <div id="status">Idle</div>
  <a id="downloadLink" href="/report.txt" download="sample_report.txt">Download Report</a>
  <a id="captchaLink" href="/captcha">Captcha Page</a>
  <canvas id="uiCanvas" width="240" height="80"></canvas>
</body>
</html>"""

_CAPTCHA_HTML = """<!doctype html>
<html><head><title>Security Check</title></head>
<body><h2>Please verify you are human - reCAPTCHA</h2></body></html>"""


def _start_fixture_server() -> tuple[socketserver.TCPServer, int]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/report.txt":
                body = b"AI-OS downloaded artifact content\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Disposition", 'attachment; filename="sample_report.txt"')
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/captcha":
                body = _CAPTCHA_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)
            else:
                body = _FIXTURE_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_windows_input_hotkeys_clipboard_and_estop() -> None:
    if platform.system().lower() != "windows":
        pytest.skip("WindowsInputAdapter live tests require Windows OS.")
    pytest.importorskip("pyperclip")
    inp = WindowsInputAdapter()
    # Forbidden hotkeys are always blocked regardless of lock screen
    with pytest.raises(PermissionError):
        inp.press_key(["ctrl", "alt", "delete"])
    with pytest.raises(PermissionError):
        inp.press_key(["win", "r"])

    # E-Stop immediately cancels subsequent input
    inp.cancel_pending_inputs()
    with pytest.raises(DesktopInputCancelledError):
        inp.move_mouse(100, 100)
    inp.reset_cancel_signal()

    if is_interactive_desktop_unlocked():
        orig_pos = inp.get_cursor_position()
        orig_clip = inp.get_clipboard()
        try:
            res = inp.move_mouse(220, 220)
            assert abs(res["actual"][0] - 220) <= 2
            assert abs(res["actual"][1] - 220) <= 2

            sentinel = "aios-clipboard-check-2026"
            assert inp.set_clipboard(sentinel) is True
            assert inp.get_clipboard() == sentinel
        finally:
            inp.reset_cancel_signal()
            inp.move_mouse(*orig_pos)
            inp.set_clipboard(orig_clip)


def test_windows_window_manager_and_uia_live_notepad() -> None:
    if platform.system().lower() != "windows":
        pytest.skip("WindowsWindowAdapter and UIA tests require Windows OS.")
    pytest.importorskip("win32con")
    pytest.importorskip("pywinauto")
    win_mgr = WindowsWindowAdapter()
    uia = WindowsUIAAdapter()

    apps = {a.app_name: a for a in win_mgr.list_apps()}
    assert "notepad" in apps
    assert "chrome" in apps or "msedge" in apps

    # Sensitive UIA field guard blocks password invocation before touching OS
    with pytest.raises(PermissionError):
        uia.invoke_element("hwnd_1", label="Account Password")

    if not is_interactive_desktop_unlocked():
        pytest.skip("Windows interactive desktop is currently locked/non-interactive; live Notepad UIA check skipped.")

    wins = win_mgr.list_windows()
    assert len(wins) >= 1

    # Launch real Notepad, move/resize, verify stale cache invalidation, type + read back via UIA, then close cleanly
    backend = CompositeComputerUseBackend(window_adapter=win_mgr, uia_adapter=uia)
    win = backend.open_app({"app_name": "notepad"})
    try:
        assert win.window_id.startswith("hwnd_")
        backend.activate_window(win.window_id)
        initial_elements = backend.read_ui_elements(win.window_id)
        assert len(initial_elements) >= 1

        moved = backend.move_window(win.window_id, 120, 120)
        assert abs(moved.bounds["x"] - 120) <= 16
        resized = backend.resize_window(win.window_id, 640, 420)
        assert abs(resized.bounds["width"] - 640) <= 24

        # Stale UIA cache must be invalidated after move/resize
        assert uia.get_cached_element(win.window_id, initial_elements[0].element_id) is None

        fresh_elements = backend.read_ui_elements(win.window_id)
        assert len(fresh_elements) >= 1
        doc = next((e for e in fresh_elements if e.role in ("document", "edit")), None)
        assert doc is not None
        assert doc.bounds["x"] >= 100 and doc.bounds["width"] <= 650

        sentinel = "AI-OS Phase 0 UIA Test"
        backend.type_text(doc.element_id, sentinel)
        readback = backend.read_element_text(win.window_id, doc.element_id)
        assert sentinel in readback
        # Clear buffer so Notepad closes cleanly without Save prompt
        backend.type_text(doc.element_id, "")
    finally:
        backend.close_window(win.window_id)
        time.sleep(0.2)


def test_windows_os_adapter_least_privilege_and_powershell(tmp_path: Path) -> None:
    os_adapter = WindowsOSAdapter(workspace_root=tmp_path)
    info = os_adapter.system_info()
    assert info["ram_total_gb"] > 0
    assert info["cpu_cores_logical"] >= 1

    procs = os_adapter.list_processes(limit=10)
    assert len(procs) >= 1

    # Jailed file operations work cleanly inside workspace
    wres = os_adapter.write_text_file("notes/hello.txt", "hello ai-os")
    assert wres["bytes_written"] == 11
    assert os_adapter.read_text_file("notes/hello.txt") == "hello ai-os"
    assert len(os_adapter.search_files("*.txt")) == 1
    os_adapter.copy_file("notes/hello.txt", "notes/hello_copy.txt")
    assert (tmp_path / "notes" / "hello_copy.txt").is_file()

    # Deletion requires explicit approval
    with pytest.raises(OSAuthorizationError):
        os_adapter.delete_file("notes/hello_copy.txt", explicit_approval=False)
    del_res = os_adapter.delete_file("notes/hello_copy.txt", explicit_approval=True)
    assert "hello_copy.txt" in del_res["deleted"]

    # System paths outside workspace are blocked
    with pytest.raises((OSAuthorizationError, WorkspaceViolation)):
        os_adapter.read_text_file(r"C:\Windows\System32\drivers\etc\hosts")

    # Allowlisted read-only PowerShell works on Windows; destructive/chained commands fail closed everywhere
    if platform.system().lower() == "windows":
        ps_ok = os_adapter.run_powershell("Get-Date")
        assert ps_ok["returncode"] == 0
        assert ps_ok["stdout"].strip() != ""

    for blocked_cmd in (
        "Remove-Item notes/hello.txt",
        "Get-Date; whoami",
        "Start-Process notepad -Verb RunAs",
    ):
        with pytest.raises(OSAuthorizationError):
            os_adapter.run_powershell(blocked_cmd)


def test_playwright_chrome_cdp_forms_tabs_uploads_downloads_and_captcha(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    srv, port = _start_fixture_server()
    base_url = f"http://127.0.0.1:{port}"
    upload_file = tmp_path / "resume.txt"
    upload_file.write_text("candidate sample", encoding="utf-8")

    # SSRF guard blocks localhost when allow_local_fixture=False
    strict_browser = PlaywrightBrowserAdapter(
        browser_kind="chrome", headless=True, workspace_root=tmp_path, allow_local_fixture=False
    )
    with pytest.raises(URLSecurityError):
        strict_browser.navigate(base_url)

    browser = PlaywrightBrowserAdapter(
        browser_kind="chrome",
        headless=True,
        workspace_root=tmp_path,
        downloads_dir=tmp_path / "downloads",
        allow_local_fixture=True,
    )
    try:
        started = browser.start()
        assert started["started"] is True
        assert started["cdp_supported"] is True

        nav = browser.navigate(base_url)
        assert nav["title"] == "AI-OS Browser Fixture"
        assert nav["challenge_detected"] is None

        # DOM extraction marks password field sensitive and refuses automated fill
        elems = browser.read_dom_elements()
        assert any(e.selector == "#companyName" for e in elems)
        pwd_el = next((e for e in elems if e.selector == "#secretPwd"), None)
        assert pwd_el is not None and pwd_el.is_sensitive is True
        with pytest.raises(PermissionError):
            browser.fill("#secretPwd", "should-never-type")

        # Form completion + JS click + content extraction
        browser.fill("#companyName", "Maple Talent Inc")
        browser.click(selector="#submitBtn")
        content = browser.extract_page_content()
        assert "Saved: Maple Talent Inc" in content["text"]
        assert content["trusted"] is False

        # File upload (workspace-jailed) and file download
        up_res = browser.upload_file("#fileUpload", "resume.txt")
        assert up_res["file"] == "resume.txt"
        dl_res = browser.download_by_click("#downloadLink")
        assert Path(dl_res["path"]).is_file()
        assert dl_res["size_bytes"] > 10

        # Chromium CDP command + viewport CaptureFrame
        ver = browser.cdp_command("Browser.getVersion")
        assert "product" in ver
        vp_frame = browser.capture_viewport()
        assert vp_frame.image_bytes.startswith(b"\x89PNG")
        assert vp_frame.width == 1280

        # Multi-tab + CAPTCHA detection (stops without bypassing)
        tab2 = browser.new_tab(f"{base_url}/captcha")
        assert len(browser.list_tabs()) == 2
        cap_content = browser.extract_page_content(tab_id=tab2["tab_id"])
        assert cap_content["challenge_detected"] == "captcha"
        assert browser.close_tab(tab2["tab_id"]) is True
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()


def test_composite_backend_honest_capabilities() -> None:
    backend = CompositeComputerUseBackend()
    caps = backend.capabilities()
    assert caps.backend_name == "composite_windows_playwright_backend"
    assert isinstance(caps.live_control_available, bool)
    if caps.available_libraries.get("playwright"):
        assert caps.browser_protocol == "playwright_cdp"
