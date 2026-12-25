"""Native Windows Win32 SendInput Mouse, Keyboard, and Clipboard Adapter (DPI-aware, E-Stop cancellable)."""

from __future__ import annotations

import ctypes
import platform
import threading
import time
from typing import Any

from app.desktop.backend import DesktopBackendUnavailableError, DesktopInputCancelledError
from app.security.desktop_permissions import is_forbidden_hotkey

# Win32 SendInput constants
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x01000
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004

_VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "meta": 0x5B,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
}

_ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", ctypes.c_uint32), ("wParamL", ctypes.c_uint16), ("wParamH", ctypes.c_uint16)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("ii", _INPUT_UNION)]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def _key_to_vk(key: str) -> int:
    k = key.strip().lower()
    if k in _VK_MAP:
        return _VK_MAP[k]
    if len(k) == 1:
        ch = k.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        if platform.system().lower() == "windows":
            vk = ctypes.windll.user32.VkKeyScanW(ord(key))
            if vk != -1:
                return vk & 0xFF
    raise ValueError(f"Unsupported key name: '{key}'.")


def is_interactive_desktop_unlocked() -> bool:
    """Return True only when running on Windows with an unlocked, writable interactive desktop session."""
    if platform.system().lower() != "windows":
        return False
    try:
        pt = _POINT()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            return False
        # Require both DESKTOP_READOBJECTS (0x01) and DESKTOP_WRITEOBJECTS (0x80)
        hdesk = ctypes.windll.user32.OpenInputDesktop(0, False, 0x0081)
        if not hdesk:
            return False
        ctypes.windll.user32.CloseDesktop(hdesk)
        # Verify foreground window visibility and actual write-input permission via zero-move SetCursorPos
        if not ctypes.windll.user32.GetForegroundWindow():
            return False
        if not ctypes.windll.user32.SetCursorPos(int(pt.x), int(pt.y)):
            return False
        return True
    except Exception:
        return False


class WindowsInputAdapter:
    """DPI-aware Win32 SendInput adapter with Unicode typing, clipboard, and instant E-Stop cancellation."""

    def __init__(self) -> None:
        self._cancel_event = threading.Event()
        self._pending = 0
        self._lock = threading.Lock()
        self._is_windows = platform.system().lower() == "windows"
        if self._is_windows:
            try:
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                pass

    def _require_windows(self) -> None:
        if not self._is_windows:
            raise DesktopBackendUnavailableError("WindowsInputAdapter requires Windows OS.")

    def _check_cancel(self) -> None:
        if self._cancel_event.is_set():
            raise DesktopInputCancelledError("Input cancelled by E-Stop.")

    def reset_cancel_signal(self) -> None:
        self._cancel_event.clear()

    def cancel_pending_inputs(self) -> int:
        self._cancel_event.set()
        with self._lock:
            return self._pending

    def _sleep_cancellable(self, seconds: float) -> None:
        if seconds <= 0:
            self._check_cancel()
            return
        with self._lock:
            self._pending += 1
        try:
            if self._cancel_event.wait(timeout=seconds):
                raise DesktopInputCancelledError("In-flight input aborted by E-Stop.")
        finally:
            with self._lock:
                self._pending = max(0, self._pending - 1)

    def _send_inputs(self, inputs: list[_INPUT]) -> None:
        self._require_windows()
        self._check_cancel()
        if not inputs:
            return
        arr = (_INPUT * len(inputs))(*inputs)
        sent = ctypes.windll.user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT))
        if sent != len(inputs):
            raise RuntimeError(f"Win32 SendInput sent {sent}/{len(inputs)} event(s).")

    def get_cursor_position(self) -> tuple[int, int]:
        self._require_windows()
        pt = _POINT()
        if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
            raise RuntimeError("GetCursorPos failed.")
        return (int(pt.x), int(pt.y))

    def move_mouse(self, x: int, y: int) -> dict[str, Any]:
        self._require_windows()
        self._check_cancel()
        if not ctypes.windll.user32.SetCursorPos(int(x), int(y)):
            raise RuntimeError(f"SetCursorPos({x}, {y}) failed.")
        actual = self.get_cursor_position()
        return {"action": "move_mouse", "target": [int(x), int(y)], "actual": list(actual)}

    def click(self, x: int, y: int, *, button: str = "left", clicks: int = 1) -> dict[str, Any]:
        self._require_windows()
        self.move_mouse(x, y)
        down_flag = _MOUSEEVENTF_RIGHTDOWN if button == "right" else _MOUSEEVENTF_LEFTDOWN
        up_flag = _MOUSEEVENTF_RIGHTUP if button == "right" else _MOUSEEVENTF_LEFTUP
        for i in range(max(1, min(clicks, 3))):
            self._send_inputs(
                [
                    _INPUT(type=_INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=down_flag))),
                    _INPUT(type=_INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=up_flag))),
                ]
            )
            if i + 1 < clicks:
                self._sleep_cancellable(0.05)
        return {"action": "click" if clicks == 1 else "double_click", "button": button, "coords": [int(x), int(y)], "clicks": clicks}

    def right_click(self, x: int, y: int) -> dict[str, Any]:
        return self.click(x, y, button="right", clicks=1)

    def double_click(self, x: int, y: int) -> dict[str, Any]:
        return self.click(x, y, button="left", clicks=2)

    def drag_drop(self, start: tuple[int, int], end: tuple[int, int], *, duration_s: float = 0.25, steps: int = 10) -> dict[str, Any]:
        self._require_windows()
        self.move_mouse(start[0], start[1])
        self._send_inputs([_INPUT(type=_INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_LEFTDOWN)))])
        try:
            n = max(2, min(int(steps), 40))
            step_delay = max(0.0, float(duration_s)) / n
            for i in range(1, n + 1):
                t = i / float(n)
                cx = int(round(start[0] + (end[0] - start[0]) * t))
                cy = int(round(start[1] + (end[1] - start[1]) * t))
                self.move_mouse(cx, cy)
                if step_delay > 0:
                    self._sleep_cancellable(step_delay)
        finally:
            # Always release left button even if cancelled mid-drag!
            arr = (_INPUT * 1)(_INPUT(type=_INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_LEFTUP))))
            ctypes.windll.user32.SendInput(1, ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return {"action": "drag_drop", "start": [int(start[0]), int(start[1])], "end": [int(end[0]), int(end[1])]}

    def scroll(self, direction: str, amount: int = 3) -> dict[str, Any]:
        self._require_windows()
        d = direction.strip().lower()
        clicks = max(1, min(int(amount), 50))
        delta = 120 * clicks
        if d == "down":
            flag, mdata = _MOUSEEVENTF_WHEEL, (-delta) & 0xFFFFFFFF
        elif d == "up":
            flag, mdata = _MOUSEEVENTF_WHEEL, delta & 0xFFFFFFFF
        elif d == "right":
            flag, mdata = _MOUSEEVENTF_HWHEEL, delta & 0xFFFFFFFF
        elif d == "left":
            flag, mdata = _MOUSEEVENTF_HWHEEL, (-delta) & 0xFFFFFFFF
        else:
            raise ValueError(f"Invalid scroll direction: '{direction}'.")
        self._send_inputs([_INPUT(type=_INPUT_MOUSE, ii=_INPUT_UNION(mi=_MOUSEINPUT(mouseData=mdata, dwFlags=flag)))])
        return {"action": "scroll", "direction": d, "amount": clicks}

    def type_text(self, text: str, *, interval_s: float = 0.005) -> dict[str, Any]:
        """Type arbitrary Unicode text safely using Win32 KEYEVENTF_UNICODE (layout-independent)."""
        self._require_windows()
        self._check_cancel()
        sent_chars = 0
        for ch in text:
            self._check_cancel()
            if ch == "\n":
                self.press_key(["enter"])
            elif ch == "\t":
                self.press_key(["tab"])
            else:
                code = ord(ch)
                if code <= 0xFFFF:
                    self._send_inputs(
                        [
                            _INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=_KEYEVENTF_UNICODE))),
                            _INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))),
                        ]
                    )
                else:
                    # UTF-16 surrogate pair for characters outside BMP
                    u16 = ch.encode("utf-16-le")
                    units = [int.from_bytes(u16[i : i + 2], "little") for i in range(0, len(u16), 2)]
                    evts = []
                    for u in units:
                        evts.append(_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wScan=u, dwFlags=_KEYEVENTF_UNICODE))))
                    for u in reversed(units):
                        evts.append(_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wScan=u, dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP))))
                    self._send_inputs(evts)
            sent_chars += 1
            if interval_s > 0 and sent_chars % 8 == 0:
                self._sleep_cancellable(interval_s)
        return {"action": "type_text", "chars": sent_chars}

    def key_down(self, key: str) -> None:
        vk = _key_to_vk(key)
        self._send_inputs([_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=0)))])

    def key_up(self, key: str) -> None:
        vk = _key_to_vk(key)
        self._send_inputs([_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=_KEYEVENTF_KEYUP)))])

    def press_key(self, keys: list[str]) -> dict[str, Any]:
        """Press a single key or key combination (e.g. ['ctrl', 's']) with forbidden-hotkey enforcement."""
        self._require_windows()
        if not keys:
            raise ValueError("keys must be a non-empty list.")
        if is_forbidden_hotkey(keys):
            raise PermissionError(f"Hotkey {keys} is forbidden by desktop security policy.")
        vks = [_key_to_vk(k) for k in keys]
        down_events = [_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=0))) for vk in vks]
        up_events = [_INPUT(type=_INPUT_KEYBOARD, ii=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=_KEYEVENTF_KEYUP))) for vk in reversed(vks)]
        self._send_inputs(down_events)
        try:
            self._sleep_cancellable(0.02)
        finally:
            arr = (_INPUT * len(up_events))(*up_events)
            ctypes.windll.user32.SendInput(len(up_events), ctypes.byref(arr), ctypes.sizeof(_INPUT))
        return {"action": "press_key", "keys": list(keys)}

    def get_clipboard(self) -> str:
        self._check_cancel()
        import pyperclip  # type: ignore[import-untyped]

        return str(pyperclip.paste() or "")

    def set_clipboard(self, text: str) -> bool:
        self._check_cancel()
        import pyperclip  # type: ignore[import-untyped]

        pyperclip.copy(str(text))
        return True
