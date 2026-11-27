"""Workspace-jailed OpenHands software engineering adapter (lazy SDK import, gated TerminalTool)."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

env_path = REPO_ROOT / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

from services.common.service_runtime import ServiceExecutionError, ServiceRuntimeGuard

# Lazy optional SDK symbols (patched cleanly in unit tests when SDK is absent)
try:
    from openhands.sdk import Agent, Conversation, LLM, Tool
    _SDK_AVAILABLE = True
except Exception:
    Agent = None  # type: ignore[assignment]
    Conversation = None  # type: ignore[assignment]
    LLM = None  # type: ignore[assignment]
    Tool = None  # type: ignore[assignment]
    _SDK_AVAILABLE = False


class OpenHandsAdapter:
    """Coding agent adapter restricting workspace boundaries and gating terminal execution."""

    def __init__(self) -> None:
        self.ollama_base_url = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        self.model = os.getenv("OPENHANDS_MODEL", os.getenv("OLLAMA_MODEL", "ollama/qwen3:8b"))
        self.sdk_available = _SDK_AVAILABLE
        self.guard = ServiceRuntimeGuard(
            service_name="openhands",
            default_workspace=(REPO_ROOT / "workspace" / "projects"),
            max_concurrency=max(1, int(os.getenv("OPENHANDS_MAX_CONCURRENCY", 1))),
        )
        self.llm = (
            LLM(model=self.model, ollama_base_url=self.ollama_base_url, api_key="ollama")
            if _SDK_AVAILABLE and LLM is not None
            else None
        )

    @staticmethod
    def _max_iterations() -> int:
        try:
            value = int(os.getenv("OPENHANDS_MAX_ITERATIONS", "25"))
        except ValueError:
            value = 25
        return max(1, min(value, 100))

    def capabilities(self) -> dict[str, Any]:
        return {
            "service": "openhands",
            "version": "2.0.0",
            "capabilities": ["code_editing", "software_engineering"] if self.sdk_available else [],
            "disabled_capabilities": ["unrestricted_terminal_tool"],
            "risk_level": "medium",
            "supports_cancellation": True,
            "sdk_available": self.sdk_available,
            "limitations": (
                "FileEditorTool scoped strictly to AI-OS workspace; TerminalTool disabled without verified OS sandbox."
                if self.sdk_available
                else "Optional 'openhands-sdk' is not installed in this Python environment."
            ),
        }

    def chat(
        self,
        prompt: str,
        context: dict[str, Any] | None = None,
        artifacts: list[Any] | None = None,
        workspace: str | None = None,
        previous_results: dict[str, Any] | None = None,
        task_id: str | None = None,
        approved: bool = False,
    ) -> dict[str, Any]:
        assisted = (context or {}).get("mode") == "ASSISTED"
        # Enforce strict workspace boundary (repo root allowed ONLY in ASSISTED mode)
        target_workspace = self.guard.resolve_jailed_workspace(
            workspace,
            allow_repo_root=assisted,
        )

        if Agent is None or Conversation is None or Tool is None:
            raise ServiceExecutionError(
                "sdk_unavailable",
                "openhands-sdk is not installed in this environment.",
                503,
            )

        tid, _cancel_event = self.guard.acquire_task(task_id)
        try:
            # Security hardening: default strictly to FileEditorTool.
            # TerminalTool is only attached when OS sandbox is explicitly verified AND approved.
            tools = [Tool(name="FileEditorTool")]
            os_sandbox_ok = os.getenv("AI_OS_OS_SANDBOX_VERIFIED", "").strip().lower() in {"1", "true"}
            if not assisted and approved and os_sandbox_ok:
                tools.append(Tool(name="TerminalTool"))

            agent = Agent(llm=self.llm, tools=tools)
            conversation = Conversation(
                agent=agent,
                workspace=str(target_workspace),
                max_iteration_per_run=self._max_iterations(),
            )
            conversation.send_message(prompt)
            conversation.run()

            return {
                "success": True,
                "service": "openhands",
                "status": "completed",
                "task_id": tid,
                "model": self.model,
                "workspace": str(target_workspace),
                "artifacts": artifacts or [],
                "metadata": {"tools_enabled": [getattr(t, "name", str(t)) for t in tools]},
            }
        except ServiceExecutionError:
            raise
        except Exception as exc:
            raise ServiceExecutionError(
                "openhands_execution_error",
                f"OpenHands execution failed: {str(exc)[:200]}",
                502,
            ) from exc
        finally:
            self.guard.release_task(tid)


adapter = OpenHandsAdapter()
