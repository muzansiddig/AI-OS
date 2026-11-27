"""Isolated, concurrency-safe Open Interpreter adapter.

Replaces the unsafe global `interpreter` singleton, `auto_run=True`, and process-wide `os.chdir()`
with workspace-jailed, per-request isolated operations. Unrestricted host shell execution is
disabled by default unless an OS-enforced sandbox is verified.
"""

from __future__ import annotations

import csv
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import config
from services.common.service_runtime import ServiceExecutionError, ServiceRuntimeGuard

_DESTRUCTIVE_RE = re.compile(
    r"\b(?:rm\s+-rf|del\s+/|format|shutdown|reboot|mkfs|powershell|cmd\.exe|bash|sudo|delete|remove|erase)\b|"
    r"(?:احذف|امسح|فرمت|اغلق الجهاز)",
    re.IGNORECASE,
)


class OpenInterpreterAdapter:
    """Stateless per-request workspace executor — zero global interpreter state, zero os.chdir."""

    def __init__(self) -> None:
        self.model = config.MODEL_NAME
        self.ollama_base_url = config.OLLAMA_BASE_URL
        self.guard = ServiceRuntimeGuard(
            service_name="open_interpreter",
            default_workspace=config.DEFAULT_WORKSPACE,
            max_concurrency=config.MAX_CONCURRENCY,
        )
        self.sdk_available = self._check_sdk()

    @staticmethod
    def _check_sdk() -> bool:
        try:
            import interpreter  # noqa: F401
            return True
        except Exception:
            return False

    def capabilities(self) -> dict[str, Any]:
        return {
            "service": "open_interpreter",
            "version": "2.0.0",
            "capabilities": ["workspace_files", "data_analysis", "read_only_inspection"],
            "disabled_capabilities": ["unrestricted_host_shell", "auto_run_global_interpreter"],
            "risk_level": "high",
            "supports_cancellation": True,
            "sdk_available": self.sdk_available,
            "sandbox_mode": config.SANDBOX_MODE,
            "os_sandbox_enforced": False,
            "limitations": (
                "Unrestricted host shell/code execution is disabled by default because no OS container "
                "sandbox is verified. Supports safe workspace inspection and bounded CSV/JSON analysis."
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
        # Strict workspace containment (never allows escaping workspace/)
        target_workspace = self.guard.resolve_jailed_workspace(workspace, allow_repo_root=False)
        tid, cancel_event = self.guard.acquire_task(task_id)

        try:
            # Block unrestricted host shell / destructive operations
            if _DESTRUCTIVE_RE.search(prompt):
                if not approved:
                    raise ServiceExecutionError(
                        "approval_required",
                        "Privileged or destructive command requires explicit user approval.",
                        403,
                    )
                raise ServiceExecutionError(
                    "sandbox_required",
                    (
                        "Unrestricted host shell execution is disabled in restricted mode. "
                        "Configure an OS-enforced sandbox before enabling shell commands."
                    ),
                    403,
                )

            if cancel_event.is_set():
                return {
                    "success": False,
                    "service": "open_interpreter",
                    "status": "cancelled",
                    "task_id": tid,
                    "workspace": str(target_workspace),
                    "message": "Task was cancelled before execution.",
                }

            result_summary = self._execute_safe_workspace_operation(
                prompt=prompt,
                workspace=target_workspace,
                cancel_event=cancel_event,
            )

            return {
                "success": True,
                "service": "open_interpreter",
                "status": "completed",
                "task_id": tid,
                "model": self.model,
                "result": result_summary,
                "workspace": str(target_workspace),
                "artifacts": artifacts or [],
                "metadata": {
                    "isolated": True,
                    "os_sandbox_enforced": False,
                    "mode": "restricted_workspace_executor",
                },
            }
        finally:
            self.guard.release_task(tid)

    @staticmethod
    def _execute_safe_workspace_operation(
        prompt: str,
        workspace: Path,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        """Perform bounded, read-only workspace inspection or CSV/JSON profiling without os.chdir."""
        entries: list[dict[str, Any]] = []
        csv_summaries: dict[str, Any] = {}
        json_summaries: dict[str, Any] = {}

        for item in sorted(workspace.iterdir())[:100]:
            if cancel_event.is_set():
                break
            if item.name.startswith(".env") or item.name == ".git":
                continue
            stat = item.stat()
            entries.append(
                {
                    "name": item.name,
                    "type": "dir" if item.is_dir() else "file",
                    "size_bytes": stat.st_size,
                }
            )
            if item.is_file() and item.suffix.lower() == ".csv" and stat.st_size <= 2_000_000:
                with item.open("r", encoding="utf-8", errors="replace", newline="") as fh:
                    reader = list(csv.reader(fh))
                csv_summaries[item.name] = {
                    "rows": max(0, len(reader) - 1),
                    "columns": reader[0][:25] if reader else [],
                }
            elif item.is_file() and item.suffix.lower() == ".json" and stat.st_size <= 1_000_000:
                try:
                    parsed = json.loads(item.read_text(encoding="utf-8", errors="replace"))
                    json_summaries[item.name] = {
                        "type": type(parsed).__name__,
                        "keys": list(parsed.keys())[:25] if isinstance(parsed, dict) else None,
                        "length": len(parsed) if isinstance(parsed, (list, dict)) else 1,
                    }
                except json.JSONDecodeError:
                    json_summaries[item.name] = {"error": "invalid_json"}

        return {
            "summary": f"Inspected workspace '{workspace.name}' safely ({len(entries)} entries).",
            "workspace_entries": entries,
            "csv_profiles": csv_summaries,
            "json_profiles": json_summaries,
            "note": (
                "Executed in restricted read-only workspace mode without mutating process CWD "
                "or invoking unrestricted host shell execution."
            ),
        }


adapter = OpenInterpreterAdapter()
