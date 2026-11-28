"""Unified Owner-Delegated Desktop Visual Control Subsystem (Backend Abstraction + Controller + E-Stop)."""

from app.desktop.backend import (
    AppInfo,
    BackendCapabilities,
    DesktopBackend,
    DesktopBackendUnavailableError,
    DesktopInputCancelledError,
    MockDesktopBackend,
    ScreenCaptureResult,
    UIElementInfo,
    UnconfiguredDesktopBackend,
    WindowInfo,
    detect_available_desktop_libraries,
)

__all__ = [
    "AppInfo",
    "BackendCapabilities",
    "DesktopBackend",
    "DesktopBackendUnavailableError",
    "DesktopInputCancelledError",
    "MockDesktopBackend",
    "ScreenCaptureResult",
    "UIElementInfo",
    "UnconfiguredDesktopBackend",
    "WindowInfo",
    "detect_available_desktop_libraries",
]
