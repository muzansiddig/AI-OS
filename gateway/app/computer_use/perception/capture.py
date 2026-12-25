"""Multi-monitor, DPI-aware screen capture with adaptive resizing and PNG/JPEG compression."""

from __future__ import annotations

import ctypes
import hashlib
import io
import platform
import time
from typing import Any, Callable

from app.computer_use.models.resource_manager import ResourceManager, resource_manager
from app.computer_use.schemas import BoundingBox, CaptureFrame, MonitorInfo


class ScreenCaptureUnavailableError(RuntimeError):
    """Raised when screen capture dependencies or display surface are unavailable."""


def _enable_windows_dpi_awareness() -> None:
    """Opt process into Per-Monitor DPI Awareness v2 on Windows so coordinates match physical pixels."""
    if platform.system().lower() != "windows":
        return
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def _windows_monitor_dpi_scale(left: int, top: int, width: int, height: int) -> float:
    """Query actual Windows DPI scale factor for a monitor rectangle (1.0 = 96 DPI)."""
    if platform.system().lower() != "windows":
        return 1.0
    try:
        class _POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        pt = _POINT(left + max(1, width // 2), top + max(1, height // 2))
        hmon = ctypes.windll.user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon:
            return 1.0
        dpi_x = ctypes.c_uint(96)
        dpi_y = ctypes.c_uint(96)
        res = ctypes.windll.shcore.GetDpiForMonitor(
            ctypes.c_void_p(hmon), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
        )
        if res == 0 and dpi_x.value > 0:
            return round(dpi_x.value / 96.0, 3)
    except Exception:
        pass
    return 1.0


RawGrabFn = Callable[[dict[str, int] | None, int], tuple[bytes, int, int, int, int, float]]


class ScreenCaptureEngine:
    """Real-time and on-demand multi-monitor screen capture with adaptive downscaling."""

    def __init__(
        self,
        *,
        res_manager: ResourceManager | None = None,
        raw_grabber: RawGrabFn | None = None,
    ) -> None:
        self._rm = res_manager or resource_manager
        self._raw_grabber = raw_grabber
        _enable_windows_dpi_awareness()

    def list_monitors(self) -> list[MonitorInfo]:
        """Enumerate connected physical monitors with bounds and DPI scaling."""
        try:
            import mss  # type: ignore[import-untyped]
        except Exception as exc:
            raise ScreenCaptureUnavailableError(f"mss screen capture library not installed: {exc}") from exc

        monitors: list[MonitorInfo] = []
        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            # sct.monitors[0] is virtual bounding box across all monitors; 1..N are physical monitors
            for idx, mon in enumerate(sct.monitors[1:], start=1):
                left = int(mon["left"])
                top = int(mon["top"])
                width = int(mon["width"])
                height = int(mon["height"])
                dpi_scale = _windows_monitor_dpi_scale(left, top, width, height)
                monitors.append(
                    MonitorInfo(
                        monitor_id=idx,
                        left=left,
                        top=top,
                        width=width,
                        height=height,
                        dpi_scale=dpi_scale,
                        is_primary=(left == 0 and top == 0) or idx == 1,
                    )
                )
        return monitors

    def capture(
        self,
        *,
        monitor_id: int = 1,
        region: BoundingBox | None = None,
        window_id: str | None = None,
        max_width: int | None = None,
        image_format: str = "PNG",
        jpeg_quality: int = 82,
    ) -> CaptureFrame:
        """Capture a monitor or region, resize adaptively, and return a hashed CaptureFrame."""
        if self._raw_grabber is not None:
            reg_dict = region.to_dict() if region else None
            raw_bytes, orig_w, orig_h, out_w, out_h, dpi = self._raw_grabber(reg_dict, monitor_id)
            media = "image/jpeg" if image_format.upper() in {"JPG", "JPEG"} else "image/png"
            return CaptureFrame(
                image_bytes=raw_bytes,
                media_type=media,
                width=out_w,
                height=out_h,
                original_width=orig_w,
                original_height=orig_h,
                scale_x=(orig_w / out_w) if out_w else 1.0,
                scale_y=(orig_h / out_h) if out_h else 1.0,
                monitor_id=monitor_id,
                dpi_scale=dpi,
                sha256=hashlib.sha256(raw_bytes).hexdigest(),
                region=region,
                window_id=window_id,
                captured_at=time.time(),
            )

        try:
            import mss  # type: ignore[import-untyped]
            from PIL import Image
        except Exception as exc:
            raise ScreenCaptureUnavailableError(f"Screen capture dependencies missing (mss/Pillow): {exc}") from exc

        mss_cls = getattr(mss, "MSS", mss.mss)
        with mss_cls() as sct:
            if region is not None:
                grab_box = {
                    "left": int(region.x),
                    "top": int(region.y),
                    "width": max(1, int(region.width)),
                    "height": max(1, int(region.height)),
                }
                eff_region = region
                dpi = _windows_monitor_dpi_scale(grab_box["left"], grab_box["top"], grab_box["width"], grab_box["height"])
            else:
                mon_idx = monitor_id if 0 <= monitor_id < len(sct.monitors) else 1
                if mon_idx >= len(sct.monitors):
                    raise ScreenCaptureUnavailableError("No physical monitor detected for screen capture.")
                mon = sct.monitors[mon_idx]
                grab_box = {
                    "left": int(mon["left"]),
                    "top": int(mon["top"]),
                    "width": int(mon["width"]),
                    "height": int(mon["height"]),
                }
                eff_region = BoundingBox(grab_box["left"], grab_box["top"], grab_box["width"], grab_box["height"])
                dpi = _windows_monitor_dpi_scale(grab_box["left"], grab_box["top"], grab_box["width"], grab_box["height"])

            try:
                shot = sct.grab(grab_box)
            except Exception as exc:
                raise ScreenCaptureUnavailableError(
                    f"Screen capture failed (display may be locked, asleep, or non-interactive): {exc}"
                ) from exc
            img = Image.frombytes("RGB", shot.size, shot.rgb)

        orig_w, orig_h = img.size
        target_max_w = max_width if max_width is not None else self._rm.recommended_image_width()
        if target_max_w and orig_w > target_max_w:
            ratio = target_max_w / float(orig_w)
            new_w = max(1, int(round(orig_w * ratio)))
            new_h = max(1, int(round(orig_h * ratio)))
            img = img.resize((new_w, new_h), Image.Resampling.BILINEAR)

        out_w, out_h = img.size
        buf = io.BytesIO()
        fmt_up = image_format.strip().upper()
        if fmt_up in {"JPG", "JPEG"}:
            img.save(buf, format="JPEG", quality=max(40, min(95, int(jpeg_quality))), optimize=True)
            media_type = "image/jpeg"
        else:
            img.save(buf, format="PNG", compress_level=6)
            media_type = "image/png"
        data = buf.getvalue()

        return CaptureFrame(
            image_bytes=data,
            media_type=media_type,
            width=out_w,
            height=out_h,
            original_width=orig_w,
            original_height=orig_h,
            scale_x=(orig_w / float(out_w)) if out_w else 1.0,
            scale_y=(orig_h / float(out_h)) if out_h else 1.0,
            monitor_id=monitor_id,
            dpi_scale=dpi,
            sha256=hashlib.sha256(data).hexdigest(),
            region=eff_region,
            window_id=window_id,
            captured_at=time.time(),
        )
