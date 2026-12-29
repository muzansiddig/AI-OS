"""Windows UI Automation (UIA) Adapter executing safely on a dedicated COM-initialized worker thread."""

from __future__ import annotations

import concurrent.futures
import platform
import queue
import sys
import threading
from typing import Any, Callable

from app.computer_use.schemas import BoundingBox, DetectedElement
from app.desktop.backend import DesktopBackendUnavailableError, UIElementInfo
from app.security.desktop_permissions import is_sensitive_ui_element


def _parse_hwnd(window_id: str) -> int:
    raw = str(window_id or "").strip()
    if raw.startswith("hwnd_"):
        raw = raw[5:]
    return int(raw)


class _COMWorkerThread:
    """Single-threaded COM apartment (MTA) executor preventing RPC_E_CHANGED_MODE in FastAPI threads."""

    def __init__(self) -> None:
        self._tasks: queue.Queue[tuple[Callable[[], Any], concurrent.futures.Future[Any]] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, name="aios-uia-com-worker", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        coinit_done = False
        try:
            if not hasattr(sys, "coinit_flags") and "pywinauto" not in sys.modules:
                sys.coinit_flags = 0  # type: ignore[attr-defined]
            import comtypes  # type: ignore[import-untyped]

            comtypes.CoInitializeEx(0)  # COINIT_MULTITHREADED
            coinit_done = True
        except Exception:
            pass
        try:
            while True:
                item = self._tasks.get()
                if item is None:
                    break
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn())
                    except Exception as exc:
                        fut.set_exception(exc)
        finally:
            if coinit_done:
                try:
                    import comtypes  # type: ignore[import-untyped]

                    comtypes.CoUninitialize()
                except Exception:
                    pass

    def submit(self, fn: Callable[[], Any], *, timeout: float = 10.0) -> Any:
        self._ensure_started()
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._tasks.put((fn, fut))
        return fut.result(timeout=timeout)


class WindowsUIAAdapter:
    """Inspects and interacts with native Windows UI Automation trees with sensitive-field protection."""

    def __init__(self) -> None:
        self._is_windows = platform.system().lower() == "windows"
        self._worker = _COMWorkerThread()
        # Ephemeral per-window snapshot cache mapping element_id -> DetectedElement
        self._last_elements: dict[str, dict[str, DetectedElement]] = {}
        # Live UIA wrappers strictly accessed on _COMWorkerThread (invalidated on move/resize/close)
        self._last_wrappers: dict[str, dict[str, Any]] = {}

    def invalidate_window(self, window_id: str) -> None:
        """Drop stale cached bounds/wrappers after a window moves, resizes, minimizes, maximizes, or closes."""
        self._last_elements.pop(window_id, None)
        self._last_wrappers.pop(window_id, None)

    def _require_windows(self) -> None:
        if not self._is_windows:
            raise DesktopBackendUnavailableError("WindowsUIAAdapter requires Windows OS.")

    @staticmethod
    def _rect_to_bounds(ctrl: Any) -> BoundingBox:
        rect = ctrl.rectangle()
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))
        return BoundingBox(int(rect.left), int(rect.top), w, h)

    @staticmethod
    def _resolve_wrapper_in_worker(
        window_id: str,
        hwnd: int,
        *,
        cached_wrapper: Any | None = None,
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
    ) -> Any:
        """Resolve a live UIA control wrapper inside the COM worker thread (supports Win11 RichEditD2DPT)."""
        from pywinauto import Desktop  # type: ignore[import-untyped]

        if cached_wrapper is not None:
            try:
                _ = cached_wrapper.element_info.name
                return cached_wrapper
            except Exception:
                pass

        win = Desktop(backend="uia").window(handle=hwnd)
        root = win.wrapper_object()

        ct_map = {
            "button": "Button",
            "edit": "Edit",
            "document": "Document",
            "menuitem": "MenuItem",
            "tabitem": "TabItem",
            "checkbox": "CheckBox",
            "combobox": "ComboBox",
            "listitem": "ListItem",
        }
        target_ct = ct_map.get((role or "").lower()) if role else None

        # Use descendants() rather than child_window() because Win11 XAML/Notepad hides RichEditD2DPT from child_window lookup
        candidates = root.descendants(control_type=target_ct) if target_ct else root.descendants()
        if automation_id:
            for c in candidates:
                try:
                    if str(getattr(c.element_info, "automation_id", "") or "").strip() == automation_id:
                        return c
                except Exception:
                    continue
        if label:
            label_low = label.strip().lower()
            for c in candidates:
                try:
                    if str(getattr(c.element_info, "name", "") or "").strip().lower() == label_low:
                        return c
                except Exception:
                    continue
        raise LookupError(
            f"UIA element not found in window '{window_id}' (automation_id={automation_id!r}, label={label!r}, role={role!r})."
        )

    def read_elements(
        self,
        window_id: str,
        *,
        max_elements: int = 120,
        max_depth: int = 6,
        timeout: float = 8.0,
    ) -> list[DetectedElement]:
        """Traverse the UIA tree of `window_id` and return normalized DetectedElement objects."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)

        def _inspect() -> list[DetectedElement]:
            from pywinauto import Desktop  # type: ignore[import-untyped]

            win = Desktop(backend="uia").window(handle=hwnd)
            root = win.wrapper_object()
            out: list[DetectedElement] = []
            wrappers: dict[str, Any] = {}

            def _walk(ctrl: Any, depth: int) -> None:
                if len(out) >= max_elements or depth > max_depth:
                    return
                try:
                    info = ctrl.element_info
                    rect = ctrl.rectangle()
                    w = max(0, int(rect.right - rect.left))
                    h = max(0, int(rect.bottom - rect.top))
                    ctrl_type = str(getattr(info, "control_type", "") or "Control")
                    name = str(getattr(info, "name", "") or "").strip()
                    auto_id = str(getattr(info, "automation_id", "") or "").strip() or None
                    enabled = bool(getattr(info, "enabled", True))
                    is_pwd = False
                    try:
                        is_pwd = bool(ctrl.iface_value) and "password" in (name.lower() + " " + (auto_id or "").lower())
                    except Exception:
                        is_pwd = "password" in (name.lower() + " " + (auto_id or "").lower())

                    if w >= 6 and h >= 6 and (name or auto_id or ctrl_type in {"Edit", "Document", "Button", "MenuItem", "TabItem", "CheckBox", "ComboBox", "ListItem"}):
                        el_id = f"uia_{hwnd}_{len(out) + 1}"
                        sensitive = is_sensitive_ui_element(
                            element_id=auto_id or el_id,
                            label=name,
                            role=ctrl_type,
                            is_password=is_pwd,
                        )
                        out.append(
                            DetectedElement(
                                element_id=el_id,
                                source="uia",
                                role=ctrl_type.lower(),
                                label="[SENSITIVE_FIELD]" if sensitive else (name or auto_id or ctrl_type),
                                bounds=BoundingBox(int(rect.left), int(rect.top), w, h),
                                confidence=0.98,
                                automation_id=auto_id,
                                enabled=enabled,
                                is_sensitive=sensitive,
                                attributes={"control_type": ctrl_type, "hwnd": hwnd},
                            )
                        )
                        wrappers[el_id] = ctrl
                except Exception:
                    pass

                if depth < max_depth and len(out) < max_elements:
                    try:
                        for child in ctrl.children():
                            if len(out) >= max_elements:
                                break
                            _walk(child, depth + 1)
                    except Exception:
                        pass

            _walk(root, 0)
            return out, wrappers

        elements, wrappers = self._worker.submit(_inspect, timeout=timeout)
        self._last_elements[window_id] = {e.element_id: e for e in elements}
        self._last_wrappers[window_id] = wrappers
        return elements

    def read_ui_element_infos(self, window_id: str, *, max_elements: int = 120) -> list[UIElementInfo]:
        """Convert UIA elements into DesktopBackend's legacy UIElementInfo dataclass."""
        detected = self.read_elements(window_id, max_elements=max_elements)
        return [
            UIElementInfo(
                element_id=e.element_id,
                window_id=window_id,
                role=e.role,
                label=e.label,
                bounds=e.bounds.to_dict(),
                is_password=e.is_sensitive,
                is_sensitive=e.is_sensitive,
                enabled=e.enabled,
            )
            for e in detected
        ]

    def get_cached_element(self, window_id: str, element_id: str) -> DetectedElement | None:
        return self._last_elements.get(window_id, {}).get(element_id)

    def invoke_element(
        self,
        window_id: str,
        *,
        element_id: str | None = None,
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Invoke or click a UIA element semantically (resolving fresh live bounds, never stale coordinates)."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if is_sensitive_ui_element(element_id=automation_id or element_id, label=label, role=role):
            raise PermissionError("Refused UIA invocation on sensitive credential/password element.")
        cached_wrapper = self._last_wrappers.get(window_id, {}).get(element_id or "")

        def _do_invoke() -> dict[str, Any]:
            ctrl = self._resolve_wrapper_in_worker(
                window_id,
                hwnd,
                cached_wrapper=cached_wrapper,
                automation_id=automation_id,
                label=label,
                role=role,
            )
            if hasattr(ctrl, "invoke"):
                try:
                    ctrl.invoke()
                    return {"action": "uia_invoke", "window_id": window_id, "mode": "uia_invoke_pattern"}
                except Exception:
                    pass
            bounds = self._rect_to_bounds(ctrl)
            if bounds.x < -1000 or bounds.y < -1000 or bounds.width <= 0 or bounds.height <= 0:
                raise RuntimeError(f"Element in '{window_id}' is off-screen or minimized (bounds={bounds.to_dict()}).")
            ctrl.click_input()
            return {"action": "uia_click", "window_id": window_id, "mode": "uia_click_input", "bounds": bounds.to_dict()}

        return self._worker.submit(_do_invoke, timeout=timeout)

    def read_element_text(
        self,
        window_id: str,
        *,
        element_id: str | None = None,
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
        timeout: float = 6.0,
    ) -> str:
        """Read text from a non-sensitive UIA Edit/Document control via ValuePattern or TextPattern (no clipboard used)."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if is_sensitive_ui_element(element_id=automation_id or element_id, label=label, role=role):
            raise PermissionError("Refused reading text from sensitive credential/password element.")
        cached_wrapper = self._last_wrappers.get(window_id, {}).get(element_id or "")

        def _do_read() -> str:
            ctrl = self._resolve_wrapper_in_worker(
                window_id,
                hwnd,
                cached_wrapper=cached_wrapper,
                automation_id=automation_id,
                label=label,
                role=role,
            )
            try:
                if getattr(ctrl, "iface_text", None) is not None:
                    return str(ctrl.iface_text.DocumentRange.GetText(-1) or "")
            except Exception:
                pass
            try:
                if hasattr(ctrl, "get_value"):
                    return str(ctrl.get_value() or "")
            except Exception:
                pass
            try:
                if getattr(ctrl, "iface_value", None) is not None:
                    return str(ctrl.iface_value.CurrentValue or "")
            except Exception:
                pass
            return str(ctrl.window_text() or "")

        return self._worker.submit(_do_read, timeout=timeout)

    def set_element_text(
        self,
        window_id: str,
        *,
        text: str,
        element_id: str | None = None,
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Set text into a non-sensitive UIA Edit/Document control via ValuePattern or fresh-focused SendInput."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if is_sensitive_ui_element(element_id=automation_id or element_id, label=label, role=role):
            raise PermissionError("Refused UIA text entry on sensitive credential/password element.")
        cached_wrapper = self._last_wrappers.get(window_id, {}).get(element_id or "")

        def _do_set_text() -> dict[str, Any]:
            import ctypes

            from app.computer_use.adapters.windows_input import WindowsInputAdapter

            ctrl = self._resolve_wrapper_in_worker(
                window_id,
                hwnd,
                cached_wrapper=cached_wrapper,
                automation_id=automation_id,
                label=label,
                role=role,
            )
            # First try semantic UIA ValuePattern / set_edit_text (works without moving mouse or stealing focus)
            if hasattr(ctrl, "set_edit_text"):
                try:
                    ctrl.set_edit_text(text)
                    return {"action": "uia_set_text", "window_id": window_id, "chars": len(text), "mode": "uia_value_pattern"}
                except Exception:
                    pass
            try:
                if getattr(ctrl, "iface_value", None) is not None and not ctrl.iface_value.CurrentIsReadOnly:
                    ctrl.iface_value.SetValue(text)
                    return {"action": "uia_set_text", "window_id": window_id, "chars": len(text), "mode": "uia_iface_value"}
            except Exception:
                pass

            # Otherwise verify window is foreground and click inside FRESH on-screen element bounds before Unicode typing
            fg = int(ctypes.windll.user32.GetForegroundWindow() or 0)
            if fg != hwnd:
                raise RuntimeError(
                    f"Refused UIA keyboard input: target window '{window_id}' is not in foreground (foreground=hwnd_{fg})."
                )
            bounds = self._rect_to_bounds(ctrl)
            if bounds.x < -1000 or bounds.y < -1000 or bounds.width <= 0 or bounds.height <= 0:
                raise RuntimeError(f"Element in '{window_id}' is off-screen or minimized (bounds={bounds.to_dict()}).")
            try:
                ctrl.set_focus()
            except Exception:
                pass
            inp = WindowsInputAdapter()
            cx, cy = bounds.center
            inp.click(cx, cy)
            inp.type_text(text)
            return {
                "action": "uia_focus_and_type",
                "window_id": window_id,
                "chars": len(text),
                "mode": "uia_fresh_bounds_unicode",
                "coords": [cx, cy],
            }

        return self._worker.submit(_do_set_text, timeout=timeout)
