"""Authenticated, SSRF-validated BrowserUse tool for CrewAI (no hardcoded unauthenticated calls)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.common.service_runtime import ServiceExecutionError, validate_urls_in_prompt

try:
    from crewai.tools import BaseTool
except Exception:
    class BaseTool:  # type: ignore[no-redef]
        name: str = ""
        description: str = ""


class BrowserUseTool(BaseTool):
    name: str = "browser_use"
    description: str = (
        "Controlled browser tool. Validates public HTTP(S) URLs against SSRF and authenticates "
        "using the internal AI-OS service token."
    )

    def _browser_url(self) -> str:
        port = int(os.getenv("BROWSER_USE_PORT", 8102))
        return f"http://127.0.0.1:{port}/chat"

    def _run(self, prompt: str) -> str:
        try:
            validate_urls_in_prompt(prompt)
        except ServiceExecutionError as exc:
            return f"Blocked by URL security policy: {exc.message}"

        token = os.getenv("AI_OS_INTERNAL_TOKEN", "").strip()
        if not token:
            return "Browser tool disabled: AI_OS_INTERNAL_TOKEN is not configured."

        try:
            response = httpx.post(
                self._browser_url(),
                json={"prompt": prompt},
                headers={"X-AI-OS-Internal-Token": token},
                timeout=60.0,
            )
            response.raise_for_status()
            data = response.json()
            return str(data.get("result", data))[:4000]
        except Exception as exc:
            return f"Browser-use unavailable: {str(exc)[:200]}"
