"""Native Windows Window Manager Adapter (Win32 API + psutil process verification)."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil

from app.desktop.backend import AppInfo, DesktopBackendUnavailableError, WindowInfo
from app.security.desktop_permissions import is_forbidden_app, is_sensitive_window_or_challenge

_BROWSER_EXECUTABLES = frozenset({"chrome", "msedge", "firefox", "brave", "opera"})

_KNOWN_WINDOWS_APPS: dict[str, tuple[str, list[str], bool]] = {
    "notepad": ("Notepad", [r"C:\Windows\System32\notepad.exe", "notepad.exe"], False),
    "calc": ("Calculator", [r"C:\Windows\System32\calc.exe", "calc.exe"], False),
    "mspaint": ("Paint", [r"C:\Windows\System32\mspaint.exe", "mspaint.exe"], False),
    "explorer": ("File Explorer", [r"C:\Windows\explorer.exe", "explorer.exe"], False),
    "chrome": (
        "Google Chrome",
        [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            "chrome.exe",
        ],
        True,
    ),
    "msedge": (
        "Microsoft Edge",
        [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            "msedge.exe",
        ],
        True,
    ),
    "firefox": (
        "Mozilla Firefox",
        [
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
            "firefox.exe",
        ],
        True,
    ),
    "code": ("Visual Studio Code", ["code.cmd", "code.exe"], False),
}


def _resolve_app_executable(candidates: list[str]) -> str | None:
    for c in candidates:
        p = Path(c)
        if p.is_absolute() and p.is_file():
            return str(p)
        found = shutil.which(c)
        if found:
            return found
    return None


def _parse_hwnd(window_id: str) -> int:
    raw = str(window_id or "").strip()
    if raw.startswith("hwnd_"):
        raw = raw[5:]
    return int(raw)


class WindowsWindowAdapter:
    """Real Win32 window enumeration, focus, move, resize, min/max, close, and safe app launching."""

    def __init__(self) -> None:
        self._is_windows = platform.system().lower() == "windows"

    def _require_windows(self) -> tuple[Any, Any, Any]:
        if not self._is_windows:
            raise DesktopBackendUnavailableError("WindowsWindowAdapter requires Windows OS.")
        try:
            import win32con  # type: ignore[import-untyped]
            import win32gui  # type: ignore[import-untyped]
            import win32process  # type: ignore[import-untyped]
        except Exception as exc:
            raise DesktopBackendUnavailableError(f"pywin32 is not installed: {exc}") from exc
        return win32gui, win32process, win32con

    def _hwnd_to_window_info(self, hwnd: int, active_hwnd: int, win32gui: Any, win32process: Any) -> WindowInfo | None:
        try:
            if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return None
            title = (win32gui.GetWindowText(hwnd) or "").strip()
            if not title:
                return None
            rect = win32gui.GetWindowRect(hwnd)
            x, y, r, b = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
            w, h = r - x, b - y
            if w <= 10 or h <= 10:
                return None
            _tid, pid = win32process.GetWindowThreadProcessId(hwnd)
            proc_name = ""
            exe_path = ""
            if pid > 0:
                try:
                    p = psutil.Process(pid)
                    proc_name = p.name()
                    exe_path = p.exe()
                except Exception:
                    proc_name = f"pid_{pid}"
                    exe_path = proc_name
            stem = proc_name[:-4].lower() if proc_name.lower().endswith(".exe") else proc_name.lower()
            app_name = stem or "unknown"
            is_browser = stem in _BROWSER_EXECUTABLES
            blocked, reason = is_sensitive_window_or_challenge(
                title=title,
                app_name=app_name,
                process_name=proc_name,
                executable_path=exe_path,
            )
            return WindowInfo(
                window_id=f"hwnd_{hwnd}",
                app_name=app_name,
                title=title,
                process_name=proc_name,
                executable_path=exe_path,
                pid=int(pid),
                is_active=(hwnd == active_hwnd),
                is_browser=is_browser,
                is_lock_screen=(reason == "lock_screen_blocked"),
                has_mfa_or_captcha=(blocked and "challenge" in reason),
                bounds={"x": x, "y": y, "width": w, "height": h},
            )
        except Exception:
            return None

    def list_windows(self) -> list[WindowInfo]:
        win32gui, win32process, _win32con = self._require_windows()
        active_hwnd = int(win32gui.GetForegroundWindow() or 0)
        results: list[WindowInfo] = []

        def _enum_cb(hwnd: int, _extra: Any) -> bool:
            info = self._hwnd_to_window_info(hwnd, active_hwnd, win32gui, win32process)
            if info is not None:
                results.append(info)
            return True

        win32gui.EnumWindows(_enum_cb, None)
        return results

    def get_active_window(self) -> WindowInfo | None:
        win32gui, win32process, _win32con = self._require_windows()
        hwnd = int(win32gui.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        return self._hwnd_to_window_info(hwnd, hwnd, win32gui, win32process)

    def activate_window(self, window_id: str) -> WindowInfo:
        win32gui, win32process, win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            raise KeyError(f"Window '{window_id}' does not exist.")
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        else:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            # Windows foreground lock fallback: briefly bring to top via BringWindowToTop
            try:
                win32gui.BringWindowToTop(hwnd)
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
        time.sleep(0.08)
        fg = int(win32gui.GetForegroundWindow() or 0)
        info = self._hwnd_to_window_info(hwnd, fg, win32gui, win32process)
        if info is None:
            raise RuntimeError(f"Failed to read activated window '{window_id}'.")
        return info

    def move_window(self, window_id: str, x: int, y: int) -> WindowInfo:
        win32gui, win32process, _win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            raise KeyError(f"Window '{window_id}' does not exist.")
        rect = win32gui.GetWindowRect(hwnd)
        w, h = max(100, int(rect[2] - rect[0])), max(100, int(rect[3] - rect[1]))
        win32gui.MoveWindow(hwnd, int(x), int(y), w, h, True)
        time.sleep(0.05)
        info = self._hwnd_to_window_info(hwnd, int(win32gui.GetForegroundWindow() or 0), win32gui, win32process)
        if info is None:
            raise RuntimeError(f"Failed to read moved window '{window_id}'.")
        return info

    def resize_window(self, window_id: str, width: int, height: int) -> WindowInfo:
        win32gui, win32process, _win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            raise KeyError(f"Window '{window_id}' does not exist.")
        rect = win32gui.GetWindowRect(hwnd)
        win32gui.MoveWindow(hwnd, int(rect[0]), int(rect[1]), max(120, int(width)), max(100, int(height)), True)
        time.sleep(0.05)
        info = self._hwnd_to_window_info(hwnd, int(win32gui.GetForegroundWindow() or 0), win32gui, win32process)
        if info is None:
            raise RuntimeError(f"Failed to read resized window '{window_id}'.")
        return info

    def minimize_window(self, window_id: str) -> bool:
        win32gui, _p, win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            raise KeyError(f"Window '{window_id}' does not exist.")
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        return True

    def maximize_window(self, window_id: str) -> bool:
        win32gui, _p, win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            raise KeyError(f"Window '{window_id}' does not exist.")
        win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        return True

    def close_window(self, window_id: str) -> bool:
        win32gui, _p, win32con = self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if not win32gui.IsWindow(hwnd):
            return False
        win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        return True

    def list_apps(self) -> list[AppInfo]:
        apps: list[AppInfo] = []
        for app_name, (display, candidates, is_browser) in _KNOWN_WINDOWS_APPS.items():
            exe = _resolve_app_executable(candidates)
            if exe:
                apps.append(AppInfo(app_name=app_name, display_name=display, executable_path=exe, is_browser=is_browser))
        return apps

    def open_app(self, app_spec: dict[str, Any], *, wait_timeout_s: float = 8.0) -> WindowInfo:
        """Launch a registered non-forbidden Windows app and wait for its main window."""
        self._require_windows()
        app_name = str(app_spec.get("app_name") or "").strip().lower()
        if not app_name:
            raise ValueError("app_name is required to open an application.")
        if is_forbidden_app(app_name):
            raise PermissionError(f"Application '{app_name}' is forbidden by security policy.")

        known = _KNOWN_WINDOWS_APPS.get(app_name)
        exe: str | None = None
        if known:
            exe = _resolve_app_executable(known[1])
        elif app_spec.get("executable_path"):
            cand = str(app_spec["executable_path"]).strip()
            if is_forbidden_app(executable_path=cand):
                raise PermissionError(f"Executable '{cand}' is forbidden by security policy.")
            if Path(cand).is_file():
                exe = cand
        if not exe:
            raise KeyError(f"Application '{app_name}' is not installed or registered on this host.")

        before_ids = {w.window_id for w in self.list_windows()}
        args = [exe]
        extra = app_spec.get("args")
        if isinstance(extra, list):
            args.extend(str(a) for a in extra[:10])
        elif app_spec.get("file_path"):
            args.append(str(app_spec["file_path"]))
        elif app_spec.get("url"):
            args.append(str(app_spec["url"]))

        proc = subprocess.Popen(args, shell=False, env=dict(os.environ))
        deadline = time.monotonic() + max(1.0, float(wait_timeout_s))
        while time.monotonic() < deadline:
            wins = self.list_windows()
            # Prefer exact PID match first, then newly created window of same app name (Windows 11 Notepad/Calc spawn UWP child PIDs)
            for w in wins:
                if w.pid == proc.pid:
                    return w
            for w in wins:
                if w.window_id not in before_ids and (app_name in w.app_name.lower() or app_name in w.title.lower()):
                    return w
            time.sleep(0.15)

        # Fallback: return any existing window matching app_name if app reused an existing instance
        for w in self.list_windows():
            if app_name in w.app_name.lower() or app_name in w.title.lower():
                return w
        raise TimeoutError(f"Launched '{app_name}' (pid={proc.pid}), but no visible window appeared within {wait_timeout_s:.1f}s.")
