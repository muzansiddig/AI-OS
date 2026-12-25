"""Windows UI Automation (UIA) Adapter executing safely on a dedicated COM-initialized worker thread."""

from __future__ import annotations

import concurrent.futures
import platform
import queue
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
        # Ephemeral per-window snapshot cache mapping element_id -> (hwnd, runtime_id / automation_id / label / bounds)
        self._last_elements: dict[str, dict[str, DetectedElement]] = {}

    def _require_windows(self) -> None:
        if not self._is_windows:
            raise DesktopBackendUnavailableError("WindowsUIAAdapter requires Windows OS.")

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
            return out

        elements = self._worker.submit(_inspect, timeout=timeout)
        self._last_elements[window_id] = {e.element_id: e for e in elements}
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
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Invoke or click a UIA element semantically (never stale coordinates if found by automation_id/label)."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if is_sensitive_ui_element(element_id=automation_id, label=label, role=role):
            raise PermissionError("Refused UIA invocation on sensitive credential/password element.")

        def _do_invoke() -> dict[str, Any]:
            from pywinauto import Desktop  # type: ignore[import-untyped]

            win = Desktop(backend="uia").window(handle=hwnd)
            kwargs: dict[str, Any] = {}
            if automation_id:
                kwargs["auto_id"] = automation_id
            if label:
                kwargs["title"] = label
            if role:
                # Map lowercase role back to pywinauto control_type capitalization when standard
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
                if role.lower() in ct_map:
                    kwargs["control_type"] = ct_map[role.lower()]
            ctrl = win.child_window(**kwargs).wrapper_object()
            if hasattr(ctrl, "invoke"):
                try:
                    ctrl.invoke()
                    return {"action": "uia_invoke", "window_id": window_id, "mode": "uia_invoke_pattern"}
                except Exception:
                    pass
            ctrl.click_input()
            return {"action": "uia_click", "window_id": window_id, "mode": "uia_click_input"}

        return self._worker.submit(_do_invoke, timeout=timeout)

    def set_element_text(
        self,
        window_id: str,
        *,
        text: str,
        automation_id: str | None = None,
        label: str | None = None,
        role: str | None = None,
        timeout: float = 6.0,
    ) -> dict[str, Any]:
        """Set text into a non-sensitive UIA Edit/Document control via ValuePattern or focused typing."""
        self._require_windows()
        hwnd = _parse_hwnd(window_id)
        if is_sensitive_ui_element(element_id=automation_id, label=label, role=role):
            raise PermissionError("Refused UIA text entry on sensitive credential/password element.")

        def _do_set_text() -> dict[str, Any]:
            from pywinauto import Desktop  # type: ignore[import-untyped]

            win = Desktop(backend="uia").window(handle=hwnd)
            kwargs: dict[str, Any] = {}
            if automation_id:
                kwargs["auto_id"] = automation_id
            elif label:
                kwargs["title"] = label
            if role and role.lower() in {"edit", "document"}:
                kwargs["control_type"] = "Edit" if role.lower() == "edit" else "Document"
            ctrl = win.child_window(**kwargs).wrapper_object()
            if hasattr(ctrl, "set_edit_text"):
                try:
                    ctrl.set_edit_text(text)
                    return {"action": "uia_set_text", "window_id": window_id, "chars": len(text), "mode": "uia_value_pattern"}
                except Exception:
                    pass
            ctrl.click_input()
            ctrl.type_keys(text, with_spaces=True, with_newlines=True, pause=0.005)
            return {"action": "uia_type_keys", "window_id": window_id, "chars": len(text), "mode": "uia_type_keys"}

        return self._worker.submit(_do_set_text, timeout=timeout)
