"""Unified Playwright + Chromium CDP Browser Adapter (Chrome, Edge, Firefox).

Single interactive browser engine for AI-OS:
- Runs Playwright's async API on a dedicated background event-loop thread so both sync callers
  and FastAPI async endpoints work seamlessly with zero event-loop conflicts.
- Supports Google Chrome (`channel="chrome"`), Microsoft Edge (`channel="msedge"`), and Mozilla Firefox.
- Exposes Chromium CDP sessions (`new_cdp_session`) for Chromium-specific inspection.
- Enforces SSRF protection (`validate_url`), domain allowlists, sensitive-field protection,
  untrusted content framing, and CAPTCHA/MFA/paywall detection (stops for human handoff; never bypasses).
- Supports persistent browser profiles, multi-tab management, dynamic JS pages, form completion,
  managed downloads, workspace-jailed uploads, and viewport CaptureFrames for visual grounding fallback.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import re
import threading
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from app.computer_use.schemas import BoundingBox, CaptureFrame, DetectedElement
from app.security.desktop_permissions import is_sensitive_ui_element
from app.security.url_validator import URLSecurityError, validate_url
from app.security.workspace_jail import WorkspaceJail
from app.workspace import WORKSPACE

BrowserEngineKind = Literal["chrome", "msedge", "chromium", "firefox"]

_CHALLENGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "captcha",
        re.compile(
            r"(?:g-recaptcha|recaptcha|hcaptcha|cf-turnstile|verify you are human|i am not a robot|"
            r"complete (?:the )?captcha|solve (?:the )?captcha|security check[^\n]{0,40}captcha)",
            re.I,
        ),
    ),
    ("anti_bot", re.compile(r"(?:attention required!\s*\|\s*cloudflare|checking your browser|just a moment\.\.\.)", re.I)),
    ("mfa_or_login", re.compile(r"(?:two-factor authentication|enter verification code|sign in to continue|log in to continue)", re.I)),
    ("paywall", re.compile(r"(?:subscribe to read|subscription required|members-only content|paywall)", re.I)),
)

_DOM_EXTRACT_JS = """
() => {
  const selectors = 'a, button, input, textarea, select, [role="button"], [role="link"], [role="textbox"], [role="menuitem"], [role="tab"], [contenteditable="true"], canvas';
  const nodes = Array.from(document.querySelectorAll(selectors)).slice(0, 180);
  const results = [];
  for (let i = 0; i < nodes.length; i++) {
    const el = nodes[i];
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity || '1') < 0.05) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const role = (el.getAttribute('role') || (tag === 'a' ? 'link' : (tag === 'input' ? (type || 'textbox') : tag))).toLowerCase();
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      (el.innerText || el.value || '').trim()
    ).replace(/\\s+/g, ' ').slice(0, 160);
    let sel = '';
    if (el.id && /^[A-Za-z][A-Za-z0-9_:-]*$/.test(el.id)) {
      sel = '#' + el.id;
    } else if (el.getAttribute('data-testid')) {
      sel = `[data-testid="${el.getAttribute('data-testid')}"]`;
    } else if (el.getAttribute('name')) {
      sel = `${tag}[name="${el.getAttribute('name')}"]`;
    } else {
      el.setAttribute('data-aios-idx', String(i));
      sel = `[data-aios-idx="${i}"]`;
    }
    results.push({
      index: i,
      tag,
      type,
      role,
      label,
      selector: sel,
      href: el.getAttribute('href') || null,
      disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      x: Math.round(rect.left),
      y: Math.round(rect.top),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
    });
  }
  return results;
}
"""


class _AsyncLoopThread:
    """Dedicated background asyncio loop thread for thread-safe Playwright execution."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._lock = threading.Lock()

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and self._thread is not None and self._thread.is_alive():
                return self._loop
            self._ready.clear()
            self._thread = threading.Thread(target=self._run, name="aios-playwright-loop", daemon=True)
            self._thread.start()
        self._ready.wait(timeout=5.0)
        if self._loop is None:
            raise RuntimeError("Failed to start Playwright background event loop.")
        return self._loop

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ready.set()
        loop.run_forever()

    def run_coro(self, coro: Any, *, timeout: float = 45.0) -> Any:
        loop = self._ensure_started()
        fut: concurrent.futures.Future[Any] = asyncio.run_coroutine_threadsafe(coro, loop)
        return fut.result(timeout=timeout)


class PlaywrightBrowserAdapter:
    """Unified interactive browser engine supporting Chrome, Edge, Firefox, and Chromium CDP."""

    def __init__(
        self,
        *,
        browser_kind: BrowserEngineKind = "chrome",
        headless: bool = False,
        profile_dir: Path | None = None,
        isolated_profile_id: str | None = None,
        downloads_dir: Path | None = None,
        workspace_root: Path | None = None,
        allowed_domains: list[str] | None = None,
        allow_local_fixture: bool = False,
        read_only_research: bool = False,
        respect_robots_txt: bool = True,
    ) -> None:
        self._browser_kind: BrowserEngineKind = browser_kind
        self._headless = bool(headless)
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)
        if profile_dir is not None:
            self._profile_dir: Path | None = Path(profile_dir).resolve()
        elif isolated_profile_id:
            safe_id = re.sub(r"[^A-Za-z0-9._-]", "_", isolated_profile_id.strip())[:48] or "default"
            self._profile_dir = self._jail.resolve_path(f"browser_profiles/{safe_id}")
        else:
            self._profile_dir = None
        self._downloads_dir = Path(downloads_dir).resolve() if downloads_dir else (self._workspace_root / "downloads").resolve()
        self._allowed_domains = [d.strip().lower() for d in (allowed_domains or []) if d.strip()]
        self._allow_local_fixture = bool(allow_local_fixture)
        self._read_only_research = bool(read_only_research)
        self._respect_robots_txt = bool(respect_robots_txt)
        self._robots_cache: dict[str, tuple[float, RobotFileParser | None]] = {}

        self._runner = _AsyncLoopThread()
        self._pw: Any | None = None
        self._browser: Any | None = None
        self._context: Any | None = None
        self._pages: dict[str, Any] = {}
        self._active_tab_id: str | None = None
        self._cdp_sessions: dict[str, Any] = {}
        self._tab_counter = 0
        self._is_started = False

    @property
    def read_only_research(self) -> bool:
        return self._read_only_research

    @property
    def profile_dir(self) -> Path | None:
        return self._profile_dir

    def _require_interactive_mutation_allowed(self, action_name: str) -> None:
        if self._read_only_research:
            raise PermissionError(
                f"Action '{action_name}' is blocked in read_only_research mode "
                "(only navigation, scrolling, tab management, and read-only DOM/accessibility extraction are permitted)."
            )

    def _check_robots_allowed(self, url: str) -> None:
        if not self._respect_robots_txt:
            return
        parsed = urlparse(url)
        if not parsed.scheme.startswith("http") or not parsed.netloc:
            return
        origin = f"{parsed.scheme}://{parsed.netloc}"
        now = time.monotonic()
        cached = self._robots_cache.get(origin)
        if cached is not None and (now - cached[0]) < 300.0:
            rp = cached[1]
            if rp is not None and not rp.can_fetch("AI-OS-SafeResearch/2.0", url):
                raise PermissionError(f"Blocked by site robots.txt policy for '{url}'.")
            return
        robots_url = f"{origin}/robots.txt"
        try:
            self._validate_target_url(robots_url)
            resp = httpx.get(robots_url, timeout=3.0, follow_redirects=False, headers={"User-Agent": "AI-OS-SafeResearch/2.0"})
            if resp.status_code == 200 and resp.text:
                rp = RobotFileParser()
                rp.parse(resp.text[:65_536].splitlines())
                self._robots_cache[origin] = (now, rp)
                if not rp.can_fetch("AI-OS-SafeResearch/2.0", url):
                    raise PermissionError(f"Blocked by site robots.txt policy for '{url}'.")
                return
        except PermissionError:
            raise
        except Exception:
            pass
        self._robots_cache[origin] = (now, None)

    @property
    def is_started(self) -> bool:
        return self._is_started

    def _validate_target_url(self, url: str) -> str:
        raw = (url or "").strip()
        parsed = urlparse(raw)
        if self._allow_local_fixture and parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost"}:
            return raw
        safe = validate_url(raw)
        if self._allowed_domains:
            host = (urlparse(safe).hostname or "").strip().lower().rstrip(".")
            matched = any(
                (host.endswith(pat[1:]) and len(host) > len(pat[1:])) if pat.startswith("*.") else (host == pat)
                for pat in self._allowed_domains
            )
            if not matched:
                raise PermissionError(f"Browser domain '{host}' is not in allowed_domains {self._allowed_domains}.")
        return safe

    def start(self) -> dict[str, Any]:
        return self._runner.run_coro(self._start_async(), timeout=30.0)

    async def _start_async(self) -> dict[str, Any]:
        if self._is_started and self._context is not None:
            return {"started": True, "browser": self._browser_kind, "active_tab_id": self._active_tab_id}
        from playwright.async_api import async_playwright

        self._downloads_dir.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()

        launch_kwargs: dict[str, Any] = {"headless": self._headless}
        if self._browser_kind == "firefox":
            launcher = self._pw.firefox
        else:
            launcher = self._pw.chromium
            if self._browser_kind in {"chrome", "msedge"}:
                launch_kwargs["channel"] = self._browser_kind

        if self._profile_dir is not None:
            self._profile_dir.mkdir(parents=True, exist_ok=True)
            self._context = await launcher.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                accept_downloads=True,
                viewport={"width": 1280, "height": 800},
                **launch_kwargs,
            )
            self._browser = self._context.browser
        else:
            self._browser = await launcher.launch(**launch_kwargs)
            self._context = await self._browser.new_context(
                accept_downloads=True,
                viewport={"width": 1280, "height": 800},
            )

        existing = list(self._context.pages)
        page = existing[0] if existing else await self._context.new_page()
        tab_id = self._register_page(page)
        self._active_tab_id = tab_id
        self._is_started = True
        return {
            "started": True,
            "browser": self._browser_kind,
            "headless": self._headless,
            "persistent_profile": str(self._profile_dir) if self._profile_dir else None,
            "active_tab_id": tab_id,
            "cdp_supported": self._browser_kind != "firefox",
        }

    def _register_page(self, page: Any) -> str:
        self._tab_counter += 1
        tid = f"tab_{self._tab_counter}"
        self._pages[tid] = page
        return tid

    def _get_active_page(self, tab_id: str | None = None) -> tuple[str, Any]:
        if not self._is_started:
            self.start()
        tid = tab_id or self._active_tab_id
        if not tid or tid not in self._pages:
            raise KeyError(f"Browser tab '{tid}' not found.")
        return tid, self._pages[tid]

    def close(self) -> None:
        if not self._is_started:
            return
        try:
            self._runner.run_coro(self._close_async(), timeout=15.0)
        except Exception:
            pass

    async def _close_async(self) -> None:
        for cdp in list(self._cdp_sessions.values()):
            try:
                await cdp.detach()
            except Exception:
                pass
        self._cdp_sessions.clear()
        self._pages.clear()
        self._active_tab_id = None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
        self._is_started = False

    def new_tab(self, url: str | None = None) -> dict[str, Any]:
        if url:
            url = self._validate_target_url(url)
            self._check_robots_allowed(url)
        return self._runner.run_coro(self._new_tab_async(url), timeout=30.0)

    async def _new_tab_async(self, url: str | None) -> dict[str, Any]:
        if not self._is_started:
            await self._start_async()
        assert self._context is not None
        page = await self._context.new_page()
        tid = self._register_page(page)
        self._active_tab_id = tid
        if url:
            await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
            self._validate_target_url(page.url)
        return {"tab_id": tid, "url": page.url, "title": await page.title()}

    def list_tabs(self) -> list[dict[str, Any]]:
        if not self._is_started:
            return []
        return self._runner.run_coro(self._list_tabs_async(), timeout=10.0)

    async def _list_tabs_async(self) -> list[dict[str, Any]]:
        tabs: list[dict[str, Any]] = []
        for tid, page in list(self._pages.items()):
            if page.is_closed():
                self._pages.pop(tid, None)
                continue
            tabs.append(
                {
                    "tab_id": tid,
                    "url": page.url,
                    "title": await page.title(),
                    "active": tid == self._active_tab_id,
                }
            )
        return tabs

    def switch_tab(self, tab_id: str) -> dict[str, Any]:
        return self._runner.run_coro(self._switch_tab_async(tab_id), timeout=10.0)

    async def _switch_tab_async(self, tab_id: str) -> dict[str, Any]:
        if tab_id not in self._pages:
            raise KeyError(f"Tab '{tab_id}' not found.")
        self._active_tab_id = tab_id
        page = self._pages[tab_id]
        await page.bring_to_front()
        return {"tab_id": tab_id, "url": page.url, "title": await page.title()}

    def close_tab(self, tab_id: str) -> bool:
        return bool(self._runner.run_coro(self._close_tab_async(tab_id), timeout=10.0))

    async def _close_tab_async(self, tab_id: str) -> bool:
        page = self._pages.pop(tab_id, None)
        self._cdp_sessions.pop(tab_id, None)
        if page is None:
            return False
        await page.close()
        if self._active_tab_id == tab_id:
            self._active_tab_id = next(iter(self._pages.keys()), None)
        return True

    def navigate(self, url: str, *, tab_id: str | None = None, wait_until: str = "domcontentloaded", timeout_ms: int = 25_000) -> dict[str, Any]:
        safe = self._validate_target_url(url)
        self._check_robots_allowed(safe)
        return self._runner.run_coro(self._navigate_async(safe, tab_id, wait_until, timeout_ms), timeout=(timeout_ms / 1000.0) + 10.0)

    async def _navigate_async(self, url: str, tab_id: str | None, wait_until: str, timeout_ms: int) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        resp = await page.goto(url, wait_until=wait_until, timeout=timeout_ms)
        # Validate final URL & any redirect chain against SSRF / allowlist
        try:
            self._validate_target_url(page.url)
            if resp is not None:
                req = resp.request
                while req is not None:
                    self._validate_target_url(req.url)
                    req = req.redirected_from
        except URLSecurityError:
            await page.goto("about:blank")
            raise
        status = resp.status if resp is not None else None
        title = await page.title()
        body_sample = (await page.inner_text("body") if await page.locator("body").count() else "")[:8000]
        challenge = self._detect_challenge(status, title, body_sample)
        return {
            "tab_id": tid,
            "url": page.url,
            "title": title,
            "status_code": status,
            "challenge_detected": challenge,
            "read_only_research": self._read_only_research,
            "trusted": False,
        }

    @staticmethod
    def _detect_challenge(status_code: int | None, title: str, text: str) -> str | None:
        if status_code == 401:
            return "login_required"
        if status_code == 402:
            return "paywall"
        if status_code == 429:
            return "rate_limited"
        hay = f"{title}\n{text}"
        for code, pat in _CHALLENGE_PATTERNS:
            if pat.search(hay):
                return code
        return None

    def read_dom_elements(self, *, tab_id: str | None = None) -> list[DetectedElement]:
        return self._runner.run_coro(self._read_dom_elements_async(tab_id), timeout=15.0)

    async def _read_dom_elements_async(self, tab_id: str | None) -> list[DetectedElement]:
        tid, page = self._get_active_page(tab_id)
        raw = await page.evaluate(_DOM_EXTRACT_JS)
        out: list[DetectedElement] = []
        for item in raw:
            role = str(item.get("role") or "control")
            label = str(item.get("label") or "").strip()
            sel = str(item.get("selector") or "")
            is_pwd = str(item.get("type") or "") == "password"
            sensitive = is_sensitive_ui_element(
                element_id=sel,
                label=label,
                role=role,
                is_password=is_pwd,
            )
            out.append(
                DetectedElement(
                    element_id=f"dom_{tid}_{item['index']}",
                    source="dom",
                    role=role,
                    label="[SENSITIVE_FIELD]" if sensitive else (label or item["tag"]),
                    bounds=BoundingBox(int(item["x"]), int(item["y"]), int(item["width"]), int(item["height"])),
                    confidence=0.98,
                    selector=sel,
                    enabled=not bool(item.get("disabled")),
                    is_sensitive=sensitive,
                    attributes={"tag": item["tag"], "href": item.get("href"), "tab_id": tid},
                )
            )
        return out

    def read_accessibility_tree(self, *, tab_id: str | None = None, max_nodes: int = 120) -> dict[str, Any]:
        """Extract the browser accessibility tree (ARIA roles/names) strictly as untrusted data."""
        return self._runner.run_coro(self._read_accessibility_tree_async(tab_id, max_nodes), timeout=15.0)

    async def _read_accessibility_tree_async(self, tab_id: str | None, max_nodes: int) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        nodes: list[dict[str, Any]] = []
        source_mode = "playwright_accessibility"
        if hasattr(page, "accessibility") and page.accessibility is not None:
            snap = await page.accessibility.snapshot(interesting_only=True)
            def _flatten(node: dict[str, Any] | None, depth: int) -> None:
                if not node or len(nodes) >= max_nodes or depth > 10:
                    return
                role = str(node.get("role") or "")
                name = str(node.get("name") or "").strip()[:160]
                if role or name:
                    sensitive = is_sensitive_ui_element(label=name, role=role)
                    nodes.append({
                        "role": role,
                        "name": "[SENSITIVE_FIELD]" if sensitive else name,
                        "depth": depth,
                        "is_sensitive": sensitive,
                    })
                for child in node.get("children") or []:
                    if len(nodes) >= max_nodes:
                        break
                    _flatten(child, depth + 1)
            _flatten(snap, 0)
        elif self._browser_kind != "firefox":
            source_mode = "cdp_ax_tree"
            ax = await self._cdp_command_async("Accessibility.getFullAXTree", {"depth": 6}, tid)
            for raw in (ax.get("nodes") or [])[:max_nodes]:
                role = str((raw.get("role") or {}).get("value") or "")
                name = str((raw.get("name") or {}).get("value") or "").strip()[:160]
                if role or name:
                    sensitive = is_sensitive_ui_element(label=name, role=role)
                    nodes.append({
                        "role": role,
                        "name": "[SENSITIVE_FIELD]" if sensitive else name,
                        "is_sensitive": sensitive,
                    })
        return {"tab_id": tid, "url": page.url, "source": source_mode, "nodes": nodes, "trusted": False}

    def click(self, *, selector: str | None = None, coords: tuple[int, int] | None = None, tab_id: str | None = None) -> dict[str, Any]:
        self._require_interactive_mutation_allowed("click")
        return self._runner.run_coro(self._click_async(selector, coords, tab_id), timeout=15.0)

    async def _click_async(self, selector: str | None, coords: tuple[int, int] | None, tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        if selector:
            await page.locator(selector).first.click(timeout=10_000)
            return {"action": "browser_click", "tab_id": tid, "selector": selector, "mode": "dom"}
        if coords is not None:
            await page.mouse.click(float(coords[0]), float(coords[1]))
            return {"action": "browser_click", "tab_id": tid, "coords": [int(coords[0]), int(coords[1])], "mode": "viewport_coords"}
        raise ValueError("Either selector or coords must be provided.")

    def fill(self, selector: str, text: str, *, tab_id: str | None = None) -> dict[str, Any]:
        self._require_interactive_mutation_allowed("fill")
        if is_sensitive_ui_element(element_id=selector, label=selector):
            raise PermissionError(f"Refused filling sensitive browser field '{selector}'; human intervention required.")
        return self._runner.run_coro(self._fill_async(selector, text, tab_id), timeout=15.0)

    async def _fill_async(self, selector: str, text: str, tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        loc = page.locator(selector).first
        input_type = (await loc.get_attribute("type") or "").lower()
        if input_type == "password":
            raise PermissionError("Refused typing into HTML password input; human intervention required.")
        await loc.fill(text, timeout=10_000)
        return {"action": "browser_fill", "tab_id": tid, "selector": selector, "chars": len(text)}

    def press_key(self, key: str, *, tab_id: str | None = None) -> dict[str, Any]:
        self._require_interactive_mutation_allowed("press_key")
        return self._runner.run_coro(self._press_key_async(key, tab_id), timeout=10.0)

    async def _press_key_async(self, key: str, tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        await page.keyboard.press(key)
        return {"action": "browser_press_key", "tab_id": tid, "key": key}

    def scroll(self, direction: str = "down", amount: int = 500, *, tab_id: str | None = None) -> dict[str, Any]:
        return self._runner.run_coro(self._scroll_async(direction, amount, tab_id), timeout=10.0)

    async def _scroll_async(self, direction: str, amount: int, tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        dx, dy = 0, 0
        d = direction.strip().lower()
        px = max(50, min(int(amount), 4000))
        if d == "down":
            dy = px
        elif d == "up":
            dy = -px
        elif d == "right":
            dx = px
        elif d == "left":
            dx = -px
        await page.mouse.wheel(dx, dy)
        return {"action": "browser_scroll", "tab_id": tid, "dx": dx, "dy": dy}

    def upload_file(self, selector: str, workspace_rel_path: str, *, tab_id: str | None = None) -> dict[str, Any]:
        self._require_interactive_mutation_allowed("upload_file")
        resolved = self._jail.resolve_path(workspace_rel_path)
        if not resolved.is_file():
            raise FileNotFoundError(f"Upload file not found in workspace: {workspace_rel_path}")
        return self._runner.run_coro(self._upload_file_async(selector, str(resolved), tab_id), timeout=20.0)

    async def _upload_file_async(self, selector: str, abs_path: str, tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        await page.locator(selector).first.set_input_files(abs_path)
        return {"action": "browser_upload", "tab_id": tid, "selector": selector, "file": Path(abs_path).name}

    def download_by_click(self, selector: str, *, tab_id: str | None = None, timeout_ms: int = 20_000) -> dict[str, Any]:
        self._require_interactive_mutation_allowed("download_by_click")
        return self._runner.run_coro(self._download_by_click_async(selector, tab_id, timeout_ms), timeout=(timeout_ms / 1000.0) + 5.0)

    async def _download_by_click_async(self, selector: str, tab_id: str | None, timeout_ms: int) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        async with page.expect_download(timeout=timeout_ms) as dl_info:
            await page.locator(selector).first.click()
        dl = await dl_info.value
        suggested = re.sub(r"[^A-Za-z0-9._-]", "_", dl.suggested_filename or f"download_{int(time.time())}")
        dest = (self._downloads_dir / suggested).resolve()
        await dl.save_as(str(dest))
        return {"action": "browser_download", "tab_id": tid, "path": str(dest), "filename": suggested, "size_bytes": dest.stat().st_size}

    def capture_viewport(self, *, tab_id: str | None = None, full_page: bool = False) -> CaptureFrame:
        return self._runner.run_coro(self._capture_viewport_async(tab_id, full_page), timeout=15.0)

    async def _capture_viewport_async(self, tab_id: str | None, full_page: bool) -> CaptureFrame:
        tid, page = self._get_active_page(tab_id)
        png_bytes = await page.screenshot(type="png", full_page=full_page)
        vp = page.viewport_size or {"width": 1280, "height": 800}
        w, h = int(vp["width"]), int(vp["height"])
        return CaptureFrame(
            image_bytes=png_bytes,
            media_type="image/png",
            width=w,
            height=h,
            original_width=w,
            original_height=h,
            scale_x=1.0,
            scale_y=1.0,
            monitor_id=0,
            dpi_scale=1.0,
            sha256=hashlib.sha256(png_bytes).hexdigest(),
            region=BoundingBox(0, 0, w, h),
            window_id=tid,
            captured_at=time.time(),
        )

    def extract_page_content(self, *, tab_id: str | None = None, max_chars: int = 24_000) -> dict[str, Any]:
        """Extract visible text, links, emails, phones, and challenge flags strictly as untrusted data."""
        return self._runner.run_coro(self._extract_page_content_async(tab_id, max_chars), timeout=15.0)

    async def _extract_page_content_async(self, tab_id: str | None, max_chars: int) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        title = await page.title()
        url = page.url
        text = (await page.inner_text("body") if await page.locator("body").count() else "")[:max_chars]
        links = await page.evaluate(
            """() => Array.from(document.querySelectorAll('a[href]')).slice(0, 120).map(a => ({
                text: (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 120),
                href: a.href
            }))"""
        )
        challenge = self._detect_challenge(None, title, text[:8000])
        from app.computer_use.safety.classifier import ActionSafetyClassifier

        injection_detected = ActionSafetyClassifier.detect_untrusted_injection(text)
        return {
            "tab_id": tid,
            "url": url,
            "title": title,
            "text": text,
            "links": links,
            "challenge_detected": challenge,
            "injection_detected": injection_detected,
            "read_only_research": self._read_only_research,
            "trusted": False,
        }

    def cdp_command(self, method: str, params: dict[str, Any] | None = None, *, tab_id: str | None = None) -> dict[str, Any]:
        """Execute a Chromium DevTools Protocol (CDP) command on the active Chromium/Chrome/Edge tab."""
        if self._browser_kind == "firefox":
            raise NotImplementedError("CDP is only supported on Chromium-based browsers (chrome, msedge, chromium).")
        return self._runner.run_coro(self._cdp_command_async(method, params or {}, tab_id), timeout=15.0)

    async def _cdp_command_async(self, method: str, params: dict[str, Any], tab_id: str | None) -> dict[str, Any]:
        tid, page = self._get_active_page(tab_id)
        cdp = self._cdp_sessions.get(tid)
        if cdp is None:
            assert self._context is not None
            cdp = await self._context.new_cdp_session(page)
            self._cdp_sessions[tid] = cdp
        res = await cdp.send(method, params)
        return dict(res) if isinstance(res, dict) else {"result": res}
