"""OS-Agnostic Desktop Automation Backend Abstraction, Honest Platform Capability Detector, and Isolated Mock Backend.

HONEST PLATFORM SUPPORT POLICY:
- Never claim Windows, macOS, or Linux live GUI automation support unless the corresponding
  native library is installed AND verified in an isolated test environment.
- UnconfiguredDesktopBackend is the honest safe default when no verified native automation library
  is present: it inspects installed libraries truthfully and refuses live OS manipulation.
- MockDesktopBackend provides full deterministic simulation (windows, apps, UI accessibility tree,
  browser tabs/domains, MFA/CAPTCHA/lock-screen states, clipboard, screen capture, pending input
  cancellation) for 100% isolated testing without touching the user's real computer.
"""

from __future__ import annotations

import importlib.util
import platform
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse


class DesktopBackendUnavailableError(RuntimeError):
    """Raised when live OS desktop automation is invoked without a verified native backend."""


class DesktopInputCancelledError(InterruptedError):
    """Raised immediately when E-Stop cancels a pending or in-flight keyboard/mouse input."""


# Minimal valid 1x1 transparent PNG bytes for deterministic offline mock screen captures
_MOCK_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def detect_available_desktop_libraries() -> dict[str, bool]:
    """Truthfully probe installed Python GUI/browser automation libraries (zero assumptions)."""
    probes = (
        "pyautogui",
        "pywinauto",
        "pygetwindow",
        "uiautomation",
        "PIL",
        "mss",
        "playwright",
        "pyperclip",
    )
    return {name: bool(importlib.util.find_spec(name)) for name in probes}


@dataclass(frozen=True)
class BackendCapabilities:
    backend_name: str
    live_control_available: bool
    host_os: str
    supported_live_platforms: tuple[str, ...]
    available_libraries: dict[str, bool]
    browser_protocol: str | None
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend_name": self.backend_name,
            "live_control_available": self.live_control_available,
            "host_os": self.host_os,
            "supported_live_platforms": list(self.supported_live_platforms),
            "available_libraries": dict(self.available_libraries),
            "browser_protocol": self.browser_protocol,
            "notes": self.notes,
        }


@dataclass
class WindowInfo:
    window_id: str
    app_name: str
    title: str
    process_name: str
    executable_path: str
    pid: int
    is_active: bool = False
    is_browser: bool = False
    domain: str | None = None
    url: str | None = None
    is_lock_screen: bool = False
    has_mfa_or_captcha: bool = False
    has_paywall: bool = False
    bounds: dict[str, int] = field(default_factory=lambda: {"x": 0, "y": 0, "width": 1280, "height": 720})

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "window_id": self.window_id,
            "app_name": self.app_name,
            "title": self.title,
            "process_name": self.process_name,
            "executable_path": self.executable_path,
            "pid": self.pid,
            "is_active": self.is_active,
            "is_browser": self.is_browser,
            "domain": self.domain,
            "is_lock_screen": self.is_lock_screen,
            "has_mfa_or_captcha": self.has_mfa_or_captcha,
            "has_paywall": self.has_paywall,
            "bounds": dict(self.bounds),
        }


@dataclass
class UIElementInfo:
    element_id: str
    window_id: str
    role: str
    label: str
    bounds: dict[str, int] = field(default_factory=lambda: {"x": 10, "y": 10, "width": 120, "height": 32})
    is_password: bool = False
    is_sensitive: bool = False
    value_preview: str = ""
    enabled: bool = True

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "window_id": self.window_id,
            "role": self.role,
            "label": "[SENSITIVE_FIELD]" if (self.is_password or self.is_sensitive) else self.label,
            "bounds": dict(self.bounds),
            "is_password": self.is_password,
            "is_sensitive": self.is_sensitive,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class AppInfo:
    app_name: str
    display_name: str
    executable_path: str
    is_browser: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_name": self.app_name,
            "display_name": self.display_name,
            "executable_path": self.executable_path,
            "is_browser": self.is_browser,
        }


@dataclass(frozen=True)
class ScreenCaptureResult:
    image_bytes: bytes
    media_type: str
    width: int
    height: int
    region: dict[str, int] | None
    window_id: str | None
    captured_at: float


class DesktopBackend(ABC):
    """Unified OS abstraction for visual desktop control (13 core primitives + E-Stop cancellation)."""

    @abstractmethod
    def capabilities(self) -> BackendCapabilities:
        """Return honest capability & OS library availability report."""

    @abstractmethod
    def list_windows(self) -> list[WindowInfo]:
        """List currently visible desktop windows."""

    @abstractmethod
    def get_active_window(self) -> WindowInfo | None:
        """Return the currently focused/active window."""

    @abstractmethod
    def activate_window(self, window_id: str) -> WindowInfo:
        """Bring the specified window into focus."""

    @abstractmethod
    def close_window(self, window_id: str) -> bool:
        """Close the specified window gracefully."""

    @abstractmethod
    def capture_screen(self, region: dict[str, int] | None = None) -> ScreenCaptureResult:
        """Capture screenshot bytes for the authorized window or specified region."""

    @abstractmethod
    def read_ui_elements(self, window_id: str) -> list[UIElementInfo]:
        """Inspect accessibility/UI tree elements inside the specified window."""

    @abstractmethod
    def click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        """Click an element by accessibility ID or fallback (x, y) coordinates."""

    @abstractmethod
    def type_text(self, element_id: str, text: str) -> dict[str, Any]:
        """Type text into the specified non-sensitive UI element."""

    @abstractmethod
    def press_key(self, keys: list[str]) -> dict[str, Any]:
        """Press a key or allowed keyboard shortcut inside the active window."""

    @abstractmethod
    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        """Scroll inside the active window."""

    @abstractmethod
    def get_clipboard(self) -> str:
        """Read current clipboard text."""

    @abstractmethod
    def set_clipboard(self, text: str) -> bool:
        """Write text into the clipboard."""

    @abstractmethod
    def list_apps(self) -> list[AppInfo]:
        """List registered launchable desktop applications."""

    @abstractmethod
    def open_app(self, app_spec: dict[str, Any]) -> WindowInfo:
        """Launch an allowed application and return its created window."""

    def browser_navigate(self, window_id: str, url: str) -> WindowInfo:
        """Navigate an isolated browser window to a validated URL."""
        raise DesktopBackendUnavailableError("Browser navigation is not implemented by this backend.")

    def move_mouse(self, coords: tuple[int, int]) -> dict[str, Any]:
        """Move pointer to physical screen coordinates."""
        raise DesktopBackendUnavailableError("move_mouse is not implemented by this backend.")

    def double_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        """Double-click an element or coordinates."""
        raise DesktopBackendUnavailableError("double_click is not implemented by this backend.")

    def right_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        """Right-click an element or coordinates."""
        raise DesktopBackendUnavailableError("right_click is not implemented by this backend.")

    def drag_drop(self, start: tuple[int, int], end: tuple[int, int], duration_s: float = 0.25) -> dict[str, Any]:
        """Drag from start (x, y) to end (x, y)."""
        raise DesktopBackendUnavailableError("drag_drop is not implemented by this backend.")

    def move_window(self, window_id: str, x: int, y: int) -> WindowInfo:
        """Move a window to (x, y)."""
        raise DesktopBackendUnavailableError("move_window is not implemented by this backend.")

    def resize_window(self, window_id: str, width: int, height: int) -> WindowInfo:
        """Resize a window to (width, height)."""
        raise DesktopBackendUnavailableError("resize_window is not implemented by this backend.")

    def minimize_window(self, window_id: str) -> bool:
        """Minimize the specified window."""
        raise DesktopBackendUnavailableError("minimize_window is not implemented by this backend.")

    def maximize_window(self, window_id: str) -> bool:
        """Maximize the specified window."""
        raise DesktopBackendUnavailableError("maximize_window is not implemented by this backend.")

    def cancel_pending_inputs(self) -> int:
        """Immediately abort queued/in-flight keyboard or mouse input operations."""
        return 0

    def stop_remote_processes(self) -> int:
        """Stop or mark stopped any active remote browser/terminal automation handles."""
        return 0


class UnconfiguredDesktopBackend(DesktopBackend):
    """Honest safe default backend when no verified OS desktop automation library is installed."""

    def capabilities(self) -> BackendCapabilities:
        libs = detect_available_desktop_libraries()
        return BackendCapabilities(
            backend_name="unconfigured_safe_default",
            live_control_available=False,
            host_os=f"{platform.system()} {platform.release()}",
            supported_live_platforms=(),
            available_libraries=libs,
            browser_protocol=None,
            notes=(
                "No live OS GUI automation library (pywinauto/pyautogui/playwright/AT-SPI) is installed and verified "
                "in this environment. Live host control is disabled by default; use isolated MockDesktopBackend "
                "or install and verify a containerized Linux/OS backend separately."
            ),
        )

    def _deny(self, action: str) -> Any:
        raise DesktopBackendUnavailableError(
            f"Live desktop action '{action}' is unavailable: no verified OS automation backend is configured."
        )

    def list_windows(self) -> list[WindowInfo]:
        return self._deny("list_windows")

    def get_active_window(self) -> WindowInfo | None:
        return self._deny("get_active_window")

    def activate_window(self, window_id: str) -> WindowInfo:
        return self._deny("activate_window")

    def close_window(self, window_id: str) -> bool:
        return self._deny("close_window")

    def capture_screen(self, region: dict[str, int] | None = None) -> ScreenCaptureResult:
        return self._deny("capture_screen")

    def read_ui_elements(self, window_id: str) -> list[UIElementInfo]:
        return self._deny("read_ui_elements")

    def click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        return self._deny("click")

    def type_text(self, element_id: str, text: str) -> dict[str, Any]:
        return self._deny("type_text")

    def press_key(self, keys: list[str]) -> dict[str, Any]:
        return self._deny("press_key")

    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        return self._deny("scroll")

    def get_clipboard(self) -> str:
        return self._deny("get_clipboard")

    def set_clipboard(self, text: str) -> bool:
        return self._deny("set_clipboard")

    def list_apps(self) -> list[AppInfo]:
        return self._deny("list_apps")

    def open_app(self, app_spec: dict[str, Any]) -> WindowInfo:
        return self._deny("open_app")


class MockDesktopBackend(DesktopBackend):
    """Deterministic in-memory desktop simulation for safe isolated testing (never touches host OS)."""

    def __init__(self, *, simulated_input_delay_s: float = 0.0) -> None:
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._pending_inputs = 0
        self._remote_handles_stopped = 0
        self._simulated_input_delay_s = max(0.0, float(simulated_input_delay_s))
        self._clipboard: str = ""
        self._next_pid: int = 4100
        self.action_log: list[dict[str, Any]] = []

        self._apps: dict[str, AppInfo] = {
            "notepad": AppInfo("notepad", "Notes Editor", "/usr/bin/mock-notepad", is_browser=False),
            "calc": AppInfo("calc", "Calculator", "/usr/bin/mock-calc", is_browser=False),
            "editor": AppInfo("editor", "Code Editor", "/usr/bin/mock-editor", is_browser=False),
            "browser": AppInfo("browser", "Isolated Browser (CDP Mock)", "/usr/bin/mock-chromium", is_browser=True),
        }
        self._windows: dict[str, WindowInfo] = {}
        self._elements: dict[str, list[UIElementInfo]] = {}
        self._seed_default_windows()

    def _seed_default_windows(self) -> None:
        w_notes = WindowInfo(
            window_id="win_notes_1",
            app_name="notepad",
            title="Notes Editor - draft.txt",
            process_name="mock-notepad",
            executable_path="/usr/bin/mock-notepad",
            pid=4001,
            is_active=True,
        )
        w_browser = WindowInfo(
            window_id="win_browser_1",
            app_name="browser",
            title="Isolated Browser - docs.example.org",
            process_name="mock-chromium",
            executable_path="/usr/bin/mock-chromium",
            pid=4002,
            is_active=False,
            is_browser=True,
            domain="docs.example.org",
            url="https://docs.example.org/guide",
        )
        self._windows[w_notes.window_id] = w_notes
        self._windows[w_browser.window_id] = w_browser
        self._elements[w_notes.window_id] = [
            UIElementInfo("el_editor_body", w_notes.window_id, "textbox", "Document Body"),
            UIElementInfo("el_save_btn", w_notes.window_id, "button", "Save Draft"),
        ]
        self._elements[w_browser.window_id] = [
            UIElementInfo("el_search_box", w_browser.window_id, "textbox", "Search Documentation"),
            UIElementInfo("el_search_btn", w_browser.window_id, "button", "Search"),
            UIElementInfo("el_pwd_input", w_browser.window_id, "password", "Account Password", is_password=True, is_sensitive=True),
            UIElementInfo("el_submit_form_btn", w_browser.window_id, "button", "Submit Public Form"),
        ]

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_name="mock_isolated_desktop",
            live_control_available=False,
            host_os=f"{platform.system()} {platform.release()}",
            supported_live_platforms=(),
            available_libraries=detect_available_desktop_libraries(),
            browser_protocol="mock_cdp_isolated",
            notes="100% isolated in-memory mock desktop backend for deterministic testing; zero host OS side effects.",
        )

    def reset_cancel_signal(self) -> None:
        self._cancel_event.clear()

    def set_simulated_input_delay(self, seconds: float) -> None:
        self._simulated_input_delay_s = max(0.0, float(seconds))

    def inject_window(self, window: WindowInfo, elements: list[UIElementInfo] | None = None, *, make_active: bool = False) -> None:
        with self._lock:
            if make_active:
                for w in self._windows.values():
                    w.is_active = False
                window.is_active = True
            self._windows[window.window_id] = window
            self._elements[window.window_id] = list(elements or [])

    def _wait_or_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise DesktopInputCancelledError("Pending desktop input cancelled by E-Stop.")
        delay = self._simulated_input_delay_s
        if delay > 0:
            self._pending_inputs += 1
            try:
                # Event.wait wakes up immediately (sub-millisecond) when E-Stop sets _cancel_event!
                if self._cancel_event.wait(timeout=delay):
                    raise DesktopInputCancelledError("In-flight desktop input aborted by E-Stop.")
            finally:
                self._pending_inputs = max(0, self._pending_inputs - 1)

    def cancel_pending_inputs(self) -> int:
        self._cancel_event.set()
        return self._pending_inputs

    def stop_remote_processes(self) -> int:
        with self._lock:
            self._remote_handles_stopped += 1
            return self._remote_handles_stopped

    def list_windows(self) -> list[WindowInfo]:
        with self._lock:
            return list(self._windows.values())

    def get_active_window(self) -> WindowInfo | None:
        with self._lock:
            for w in self._windows.values():
                if w.is_active:
                    return w
            return None

    def activate_window(self, window_id: str) -> WindowInfo:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            for wid, w in self._windows.items():
                w.is_active = wid == window_id
            target = self._windows[window_id]
            self.action_log.append({"action": "activate_window", "window_id": window_id})
            return target

    def close_window(self, window_id: str) -> bool:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            was_active = self._windows[window_id].is_active
            del self._windows[window_id]
            self._elements.pop(window_id, None)
            if was_active and self._windows:
                next(iter(self._windows.values())).is_active = True
            self.action_log.append({"action": "close_window", "window_id": window_id})
            return True

    def capture_screen(self, region: dict[str, int] | None = None) -> ScreenCaptureResult:
        self._wait_or_cancel()
        active = self.get_active_window()
        return ScreenCaptureResult(
            image_bytes=_MOCK_PNG_1X1,
            media_type="image/png",
            width=region.get("width", 1280) if region else 1280,
            height=region.get("height", 720) if region else 720,
            region=dict(region) if region else None,
            window_id=active.window_id if active else None,
            captured_at=time.time(),
        )

    def read_ui_elements(self, window_id: str) -> list[UIElementInfo]:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            return list(self._elements.get(window_id, []))

    def click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        self._wait_or_cancel()
        with self._lock:
            active = self.get_active_window()
            if active is None:
                raise RuntimeError("No active window.")
            if element_id:
                elems = self._elements.get(active.window_id, [])
                matched = next((e for e in elems if e.element_id == element_id), None)
                if matched is None:
                    raise KeyError(f"UI element '{element_id}' not found in active window '{active.window_id}'.")
                rec = {"action": "click", "window_id": active.window_id, "element_id": element_id, "mode": "accessibility"}
                self.action_log.append(rec)
                return rec
            if coords is not None:
                rec = {"action": "click", "window_id": active.window_id, "coords": list(coords), "mode": "coords_fallback"}
                self.action_log.append(rec)
                return rec
            raise ValueError("Either element_id or coords must be provided for click().")

    def type_text(self, element_id: str, text: str) -> dict[str, Any]:
        self._wait_or_cancel()
        with self._lock:
            active = self.get_active_window()
            if active is None:
                raise RuntimeError("No active window.")
            elems = self._elements.get(active.window_id, [])
            matched = next((e for e in elems if e.element_id == element_id), None)
            if matched is None:
                raise KeyError(f"UI element '{element_id}' not found in active window '{active.window_id}'.")
            matched.value_preview = text[:80]
            rec = {"action": "type_text", "window_id": active.window_id, "element_id": element_id, "chars": len(text)}
            self.action_log.append(rec)
            return rec

    def press_key(self, keys: list[str]) -> dict[str, Any]:
        self._wait_or_cancel()
        with self._lock:
            active = self.get_active_window()
            if active is None:
                raise RuntimeError("No active window.")
            rec = {"action": "press_key", "window_id": active.window_id, "keys": list(keys)}
            self.action_log.append(rec)
            return rec

    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        self._wait_or_cancel()
        with self._lock:
            active = self.get_active_window()
            if active is None:
                raise RuntimeError("No active window.")
            rec = {"action": "scroll", "window_id": active.window_id, "direction": direction, "amount": int(amount)}
            self.action_log.append(rec)
            return rec

    def get_clipboard(self) -> str:
        self._wait_or_cancel()
        with self._lock:
            return self._clipboard

    def set_clipboard(self, text: str) -> bool:
        self._wait_or_cancel()
        with self._lock:
            self._clipboard = str(text)
            self.action_log.append({"action": "set_clipboard", "chars": len(self._clipboard)})
            return True

    def list_apps(self) -> list[AppInfo]:
        with self._lock:
            return list(self._apps.values())

    def open_app(self, app_spec: dict[str, Any]) -> WindowInfo:
        self._wait_or_cancel()
        app_name = str(app_spec.get("app_name") or "").strip().lower()
        with self._lock:
            if app_name not in self._apps:
                raise KeyError(f"Application '{app_name}' is not registered.")
            info = self._apps[app_name]
            self._next_pid += 1
            wid = f"win_{app_name}_{uuid.uuid4().hex[:6]}"
            for w in self._windows.values():
                w.is_active = False
            url = str(app_spec.get("url") or "").strip() or None
            domain = (urlparse(url).hostname or "").lower() if url else ("docs.example.org" if info.is_browser else None)
            win = WindowInfo(
                window_id=wid,
                app_name=info.app_name,
                title=f"{info.display_name}" + (f" - {domain}" if domain else ""),
                process_name=info.executable_path.rsplit("/", 1)[-1],
                executable_path=info.executable_path,
                pid=self._next_pid,
                is_active=True,
                is_browser=info.is_browser,
                domain=domain,
                url=url,
            )
            self._windows[wid] = win
            self._elements[wid] = [
                UIElementInfo(f"el_{app_name}_main", wid, "textbox", f"{info.display_name} Input"),
                UIElementInfo(f"el_{app_name}_ok", wid, "button", "Confirm"),
            ]
            self.action_log.append({"action": "open_app", "app_name": app_name, "window_id": wid})
            return win

    def browser_navigate(self, window_id: str, url: str) -> WindowInfo:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            win = self._windows[window_id]
            if not win.is_browser:
                raise ValueError(f"Window '{window_id}' is not a browser window.")
            domain = (urlparse(url).hostname or "").strip().lower()
            win.url = url
            win.domain = domain
            win.title = f"Isolated Browser - {domain}"
            self.action_log.append({"action": "browser_navigate", "window_id": window_id, "domain": domain})
            return win

    def move_mouse(self, coords: tuple[int, int]) -> dict[str, Any]:
        self._wait_or_cancel()
        rec = {"action": "move_mouse", "coords": [int(coords[0]), int(coords[1])]}
        self.action_log.append(rec)
        return rec

    def double_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        res = self.click(element_id=element_id, coords=coords)
        rec = {**res, "action": "double_click"}
        self.action_log.append(rec)
        return rec

    def right_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        res = self.click(element_id=element_id, coords=coords)
        rec = {**res, "action": "right_click"}
        self.action_log.append(rec)
        return rec

    def drag_drop(self, start: tuple[int, int], end: tuple[int, int], duration_s: float = 0.25) -> dict[str, Any]:
        self._wait_or_cancel()
        rec = {"action": "drag_drop", "start": list(start), "end": list(end), "duration_s": float(duration_s)}
        self.action_log.append(rec)
        return rec

    def move_window(self, window_id: str, x: int, y: int) -> WindowInfo:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            w = self._windows[window_id]
            w.bounds["x"] = int(x)
            w.bounds["y"] = int(y)
            self.action_log.append({"action": "move_window", "window_id": window_id, "x": int(x), "y": int(y)})
            return w

    def resize_window(self, window_id: str, width: int, height: int) -> WindowInfo:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            w = self._windows[window_id]
            w.bounds["width"] = max(100, int(width))
            w.bounds["height"] = max(100, int(height))
            self.action_log.append({"action": "resize_window", "window_id": window_id, "width": w.bounds["width"], "height": w.bounds["height"]})
            return w

    def minimize_window(self, window_id: str) -> bool:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            self._windows[window_id].is_active = False
            self.action_log.append({"action": "minimize_window", "window_id": window_id})
            return True

    def maximize_window(self, window_id: str) -> bool:
        self._wait_or_cancel()
        with self._lock:
            if window_id not in self._windows:
                raise KeyError(f"Window '{window_id}' not found.")
            w = self._windows[window_id]
            w.bounds = {"x": 0, "y": 0, "width": 1920, "height": 1080}
            self.action_log.append({"action": "maximize_window", "window_id": window_id})
            return True
