"""Unified Interaction Abstraction Layer — Windows Input, Window Manager, UIA, OS Control, and Playwright/CDP Browser."""

from __future__ import annotations

from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter
from app.computer_use.adapters.composite_backend import CompositeComputerUseBackend
from app.computer_use.adapters.os_windows import WindowsOSAdapter
from app.computer_use.adapters.windows_input import WindowsInputAdapter
from app.computer_use.adapters.windows_uia import WindowsUIAAdapter
from app.computer_use.adapters.windows_windows import WindowsWindowAdapter

__all__ = [
    "CompositeComputerUseBackend",
    "PlaywrightBrowserAdapter",
    "WindowsInputAdapter",
    "WindowsOSAdapter",
    "WindowsUIAAdapter",
    "WindowsWindowAdapter",
]
