"""SSRF-hardened Browser Use & Safe Web Research adapter with untrusted webpage framing and honest capability reporting."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

SERVICE_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(REPO_ROOT), str(SERVICE_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

env_path = REPO_ROOT / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

try:
    from app.web_research import (
        SOURCE_TOOL_NAME,
        UNTRUSTED_WEB_POLICY_NOTICE,
        SafeWebResearchEngine,
        WebResearchConfig,
    )
except ModuleNotFoundError:
    import importlib.util as _importlib_util

    _wr_path = Path(__file__).resolve().parent / "web_research.py"
    _wr_spec = _importlib_util.spec_from_file_location("browser_use_web_research", _wr_path)
    assert _wr_spec and _wr_spec.loader
    _wr_mod = _importlib_util.module_from_spec(_wr_spec)
    sys.modules["browser_use_web_research"] = _wr_mod
    _wr_spec.loader.exec_module(_wr_mod)
    SOURCE_TOOL_NAME = _wr_mod.SOURCE_TOOL_NAME
    UNTRUSTED_WEB_POLICY_NOTICE = _wr_mod.UNTRUSTED_WEB_POLICY_NOTICE
    SafeWebResearchEngine = _wr_mod.SafeWebResearchEngine
    WebResearchConfig = _wr_mod.WebResearchConfig
from services.common.service_runtime import (
    ServiceExecutionError,
    ServiceRuntimeGuard,
    validate_urls_in_prompt,
)

UNTRUSTED_WEBPAGE_NOTICE = UNTRUSTED_WEB_POLICY_NOTICE


class BrowserUseAdapter:
    """Browser & Safe Web Research adapter enforcing SSRF controls, bounded limits, and untrusted-content isolation."""

    def __init__(self, research_engine: SafeWebResearchEngine | None = None) -> None:
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        self.model = os.getenv("BROWSER_USE_MODEL", os.getenv("OLLAMA_MODEL", "ollama/qwen3:8b"))
        self.guard = ServiceRuntimeGuard(
            service_name="browser_use",
            default_workspace=(REPO_ROOT / "workspace" / "downloads"),
            max_concurrency=max(1, int(os.getenv("BROWSER_USE_MAX_CONCURRENCY", 2))),
        )
        self.research_engine = research_engine or SafeWebResearchEngine()
        self.sdk_available = self._check_sdk()
        self.safe_web_research_available = True

    @staticmethod
    def _check_sdk() -> bool:
        try:
            import browser_use  # noqa: F401
            return True
        except Exception:
            return False

    def capabilities(self) -> dict[str, Any]:
        caps = ["web_search", "safe_web_reading", "url_extraction", "ssrf_filtered_navigation"]
        if self.sdk_available:
            caps.append("web_browsing")
        return {
            "service": "browser_use",
            "version": "2.0.0",
            "capabilities": caps,
            "risk_level": "medium",
            "supports_cancellation": True,
            "sdk_available": self.sdk_available,
            "safe_web_research_available": self.safe_web_research_available,
            "source_tool": SOURCE_TOOL_NAME,
            "security_controls": [
                "ssrf_private_ip_block",
                "localhost_block",
                "cloud_metadata_block",
                "http_https_scheme_only",
                "redirect_ssrf_validation",
                "robots_txt_respect",
                "captcha_paywall_no_bypass",
                "bounded_pages_bytes_timeout",
                "untrusted_content_envelope",
                "prompt_injection_detection",
            ],
            "limitations": (
                "Ready with both Safe HTTP Web Research and browser-use SDK."
                if self.sdk_available
                else "Safe read-only HTTP Web Research is active; optional interactive 'browser-use' SDK is not installed."
            ),
        }

    @staticmethod
    def _build_research_config(context: dict[str, Any] | None) -> WebResearchConfig:
        ctx = context if isinstance(context, dict) else {}
        req_data = ctx.get("request_data") if isinstance(ctx.get("request_data"), dict) else {}
        merged = {**ctx, **req_data}
        return WebResearchConfig(
            max_results=int(merged.get("max_results", 3)),
            max_pages=int(merged.get("max_pages", 3)),
            max_bytes_per_page=int(merged.get("max_bytes_per_page", 131_072)),
            max_snippet_chars=int(merged.get("max_snippet_chars", 600)),
            request_timeout_seconds=float(merged.get("request_timeout_seconds", 8.0)),
            total_timeout_seconds=float(merged.get("total_timeout_seconds", 20.0)),
            respect_robots_txt=bool(merged.get("respect_robots_txt", True)),
        ).bounded()

    async def chat(
        self,
        prompt: str,
        context: dict[str, Any] | None = None,
        artifacts: list[Any] | None = None,
        workspace: str | None = None,
        previous_results: dict[str, Any] | None = None,
        task_id: str | None = None,
        trace_context: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        # Validate workspace and EVERY URL in the prompt before doing anything
        target_workspace = self.guard.resolve_jailed_workspace(workspace, allow_repo_root=False)
        validated_urls = validate_urls_in_prompt(prompt)

        ctx = context if isinstance(context, dict) else {}
        req_data = ctx.get("request_data") if isinstance(ctx.get("request_data"), dict) else {}
        explicit_urls: list[str] = []
        for container in (ctx, req_data):
            if isinstance(container.get("url"), str) and container["url"].strip():
                explicit_urls.append(container["url"].strip())
            if isinstance(container.get("urls"), list):
                explicit_urls.extend(str(u).strip() for u in container["urls"] if str(u).strip())

        tid, cancel_event = self.guard.acquire_task(task_id)
        try:
            cfg = self._build_research_config(ctx)
            research_out = await self.research_engine.research(
                prompt=prompt,
                urls=explicit_urls or None,
                config=cfg,
                cancel_event=cancel_event,
            )
            return {
                "success": True,
                "service": "browser_use",
                "status": "completed",
                "task_id": tid,
                "trace": dict(trace_context or {}),
                "model": self.model,
                "workspace": str(target_workspace),
                "validated_urls": validated_urls or [s["url"] for s in research_out["sources"]],
                "result": research_out,
                "artifacts": artifacts or [],
            }
        except ServiceExecutionError:
            raise
        except Exception as exc:
            raise ServiceExecutionError(
                "browser_use_execution_error",
                f"Safe web research execution failed: {str(exc)[:200]}",
                502,
            ) from exc
        finally:
            self.guard.release_task(tid)


adapter = BrowserUseAdapter()
