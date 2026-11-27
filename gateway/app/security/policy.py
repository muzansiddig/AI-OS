"""Independent tool/action policy engine, approval gate, and audit recorder."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.routing.intent_engine import RiskLevel
from app.security.auth import Principal
from app.security.sandbox import detect_sandbox_status
from app.security.url_validator import URLSecurityError, extract_and_validate_urls, validate_url
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation
from app.storage.database import Database, db as default_db
from app.workspace import WORKSPACE


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str
    code: str = "allowed"


class PolicyEngine:
    """Validates every tool/agent invocation independently of model output."""

    def __init__(
        self,
        database: Database | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._db = database or default_db
        self._jail = WorkspaceJail(workspace_root or WORKSPACE)

    def evaluate_tool_call(
        self,
        *,
        principal: Principal,
        tool_name: str,
        required_scope: str,
        risk_level: RiskLevel,
        arguments: dict[str, Any],
        approval_granted: bool = False,
        request_id: str | None = None,
    ) -> PolicyDecision:
        # Layer 1: Authorization scope check
        if not principal.has_scope(required_scope):
            decision = PolicyDecision(
                allowed=False,
                requires_approval=False,
                reason=f"Principal '{principal.owner_id}' lacks scope '{required_scope}'.",
                code="forbidden_scope",
            )
            self._audit(principal, tool_name, decision, request_id)
            return decision

        # Layer 2: Workspace path validation if any path/workspace argument is present
        for key in ("workspace", "path", "target_path", "file_path", "directory"):
            if key in arguments and arguments[key]:
                try:
                    self._jail.resolve_path(str(arguments[key]))
                except WorkspaceViolation as exc:
                    decision = PolicyDecision(
                        allowed=False,
                        requires_approval=False,
                        reason=str(exc),
                        code="workspace_violation",
                    )
                    self._audit(principal, tool_name, decision, request_id)
                    return decision

        # Layer 3: URL / SSRF validation for browser or URL-bearing arguments
        if "url" in arguments and arguments["url"]:
            try:
                validate_url(str(arguments["url"]))
            except URLSecurityError as exc:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=str(exc),
                    code="ssrf_blocked",
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        if tool_name in {"browser_use", "web_browse"} and "prompt" in arguments:
            try:
                extract_and_validate_urls(str(arguments["prompt"]))
            except URLSecurityError as exc:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=str(exc),
                    code="ssrf_blocked",
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        # Layer 4: Unrestricted host execution gate
        if arguments.get("unrestricted") is True or tool_name == "host_shell":
            sandbox = detect_sandbox_status()
            if not sandbox.os_sandbox_enforced:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=(
                        "Unrestricted host execution is disabled because no OS-enforced sandbox "
                        "is available in this environment."
                    ),
                    code="sandbox_required",
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        # Layer 5: Explicit execution approval for high/critical risk
        if risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL} and not approval_granted:
            decision = PolicyDecision(
                allowed=False,
                requires_approval=True,
                reason=f"Tool '{tool_name}' carries {risk_level.value} risk and requires explicit user approval.",
                code="approval_required",
            )
            self._audit(principal, tool_name, decision, request_id)
            return decision

        decision = PolicyDecision(
            allowed=True,
            requires_approval=False,
            reason="Policy checks passed.",
            code="allowed",
        )
        self._audit(principal, tool_name, decision, request_id)
        return decision

    def _audit(
        self,
        principal: Principal,
        tool_name: str,
        decision: PolicyDecision,
        request_id: str | None,
    ) -> None:
        self._db.record_audit(
            event_type="tool_policy_check",
            outcome="allow" if decision.allowed else decision.code,
            owner_id=principal.owner_id,
            request_id=request_id,
            resource=tool_name,
            details={"reason": decision.reason, "requires_approval": decision.requires_approval},
        )


policy_engine = PolicyEngine()
