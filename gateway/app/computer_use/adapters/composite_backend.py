"""Composite Computer Use Backend bridging Windows UIA/Input/Window/Capture + Playwright behind DesktopBackend."""

from __future__ import annotations

import platform
from typing import Any

from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter
from app.computer_use.adapters.windows_input import WindowsInputAdapter
from app.computer_use.adapters.windows_uia import WindowsUIAAdapter
from app.computer_use.adapters.windows_windows import WindowsWindowAdapter
from app.computer_use.perception.capture import ScreenCaptureEngine
from app.computer_use.schemas import BoundingBox
from app.desktop.backend import (
    AppInfo,
    BackendCapabilities,
    DesktopBackend,
    ScreenCaptureResult,
    UIElementInfo,
    WindowInfo,
    detect_available_desktop_libraries,
)


class CompositeComputerUseBackend(DesktopBackend):
    """Production live backend wiring native Windows UIA/Win32 + mss capture + Playwright/CDP into DesktopBackend."""

    def __init__(
        self,
        *,
        window_adapter: WindowsWindowAdapter | None = None,
        input_adapter: WindowsInputAdapter | None = None,
        uia_adapter: WindowsUIAAdapter | None = None,
        capture_engine: ScreenCaptureEngine | None = None,
        browser_adapter: PlaywrightBrowserAdapter | None = None,
    ) -> None:
        self.windows = window_adapter or WindowsWindowAdapter()
        self.inputs = input_adapter or WindowsInputAdapter()
        self.uia = uia_adapter or WindowsUIAAdapter()
        self.capture = capture_engine or ScreenCaptureEngine()
        self.browser = browser_adapter

    def capabilities(self) -> BackendCapabilities:
        libs = detect_available_desktop_libraries()
        is_win = platform.system().lower() == "windows"
        live_ready = bool(is_win and libs.get("pywinauto") and libs.get("mss"))
        return BackendCapabilities(
            backend_name="composite_windows_playwright_backend",
            live_control_available=live_ready,
            host_os=f"{platform.system()} {platform.release()}",
            supported_live_platforms=("Windows",) if live_ready else (),
            available_libraries=libs,
            browser_protocol="playwright_cdp" if libs.get("playwright") else None,
            notes=(
                "Live Windows UIA/Win32 SendInput + mss DPI-aware capture + Playwright/CDP browser backend active."
                if live_ready
                else "Windows live dependencies incomplete."
            ),
        )

    def reset_cancel_signal(self) -> None:
        self.inputs.reset_cancel_signal()

    def cancel_pending_inputs(self) -> int:
        return self.inputs.cancel_pending_inputs()

    def stop_remote_processes(self) -> int:
        if self.browser is not None and self.browser.is_started:
            self.browser.close()
            return 1
        return 0

    def list_windows(self) -> list[WindowInfo]:
        return self.windows.list_windows()

    def get_active_window(self) -> WindowInfo | None:
        return self.windows.get_active_window()

    def activate_window(self, window_id: str) -> WindowInfo:
        return self.windows.activate_window(window_id)

    def close_window(self, window_id: str) -> bool:
        return self.windows.close_window(window_id)

    def move_window(self, window_id: str, x: int, y: int) -> WindowInfo:
        return self.windows.move_window(window_id, x, y)

    def resize_window(self, window_id: str, width: int, height: int) -> WindowInfo:
        return self.windows.resize_window(window_id, width, height)

    def minimize_window(self, window_id: str) -> bool:
        return self.windows.minimize_window(window_id)

    def maximize_window(self, window_id: str) -> bool:
        return self.windows.maximize_window(window_id)

    def capture_screen(self, region: dict[str, int] | None = None) -> ScreenCaptureResult:
        box = (
            BoundingBox(int(region["x"]), int(region["y"]), int(region["width"]), int(region["height"]))
            if region
            else None
        )
        active = self.get_active_window()
        frame = self.capture.capture(region=box, window_id=active.window_id if active else None)
        return ScreenCaptureResult(
            image_bytes=frame.image_bytes,
            media_type=frame.media_type,
            width=frame.width,
            height=frame.height,
            region=frame.region.to_dict() if frame.region else None,
            window_id=frame.window_id,
            captured_at=frame.captured_at,
        )

    def read_ui_elements(self, window_id: str) -> list[UIElementInfo]:
        return self.uia.read_ui_element_infos(window_id)

    def click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        active = self.get_active_window()
        if element_id and active is not None:
            cached = self.uia.get_cached_element(active.window_id, element_id)
            if cached is not None:
                try:
                    return self.uia.invoke_element(
                        active.window_id,
                        automation_id=cached.automation_id,
                        label=cached.label,
                        role=cached.role,
                    )
                except Exception:
                    return self.inputs.click(*cached.bounds.center)
        if coords is not None:
            return self.inputs.click(int(coords[0]), int(coords[1]))
        raise ValueError("Either a resolvable element_id or coords must be provided.")

    def move_mouse(self, coords: tuple[int, int]) -> dict[str, Any]:
        return self.inputs.move_mouse(int(coords[0]), int(coords[1]))

    def double_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        if element_id:
            active = self.get_active_window()
            if active is not None:
                cached = self.uia.get_cached_element(active.window_id, element_id)
                if cached is not None:
                    return self.inputs.double_click(*cached.bounds.center)
        if coords is not None:
            return self.inputs.double_click(int(coords[0]), int(coords[1]))
        raise ValueError("Either element_id or coords must be provided for double_click.")

    def right_click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
        if element_id:
            active = self.get_active_window()
            if active is not None:
                cached = self.uia.get_cached_element(active.window_id, element_id)
                if cached is not None:
                    return self.inputs.right_click(*cached.bounds.center)
        if coords is not None:
            return self.inputs.right_click(int(coords[0]), int(coords[1]))
        raise ValueError("Either element_id or coords must be provided for right_click.")

    def drag_drop(self, start: tuple[int, int], end: tuple[int, int], duration_s: float = 0.25) -> dict[str, Any]:
        return self.inputs.drag_drop(start, end, duration_s=duration_s)

    def type_text(self, element_id: str, text: str) -> dict[str, Any]:
        active = self.get_active_window()
        if active is not None:
            cached = self.uia.get_cached_element(active.window_id, element_id)
            if cached is not None:
                try:
                    return self.uia.set_element_text(
                        active.window_id,
                        text=text,
                        automation_id=cached.automation_id,
                        label=cached.label,
                        role=cached.role,
                    )
                except Exception:
                    self.inputs.click(*cached.bounds.center)
        return self.inputs.type_text(text)

    def press_key(self, keys: list[str]) -> dict[str, Any]:
        return self.inputs.press_key(keys)

    def scroll(self, direction: str, amount: int) -> dict[str, Any]:
        return self.inputs.scroll(direction, amount)

    def get_clipboard(self) -> str:
        return self.inputs.get_clipboard()

    def set_clipboard(self, text: str) -> bool:
        return self.inputs.set_clipboard(text)

    def list_apps(self) -> list[AppInfo]:
        return self.windows.list_apps()

    def open_app(self, app_spec: dict[str, Any]) -> WindowInfo:
        return self.windows.open_app(app_spec)

    def browser_navigate(self, window_id: str, url: str) -> WindowInfo:
        if self.browser is None:
            self.browser = PlaywrightBrowserAdapter()
        nav = self.browser.navigate(url)
        return WindowInfo(
            window_id=str(nav["tab_id"]),
            app_name="browser",
            title=str(nav.get("title") or url),
            process_name="chrome.exe",
            executable_path="playwright:chrome",
            pid=1,
            is_active=True,
            is_browser=True,
            url=str(nav.get("url") or url),
            has_mfa_or_captcha=bool(nav.get("challenge_detected")),
        )
