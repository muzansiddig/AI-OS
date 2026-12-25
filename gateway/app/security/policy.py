"""Independent contextual tool/action Policy Engine (ALLOW / ASK / DENY), approval gate, and audit recorder.

Evaluates every proposed execution against:
- User / Principal (owner_id + scopes)
- Session (session_id)
- Service / Tool
- Capability
- Resource (workspace paths, URLs)
- Action (read, write, execute, dispatch)
- Risk level & execution context

Enforces deny-by-default for unknown capabilities/actions when strict capability matching is active,
and explicit DENY precedence over ASK and ALLOW.
"""

from __future__ import annotations

import fnmatch
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from app.routing.intent_engine import RiskLevel
from app.security.auth import Principal
from app.security.sandbox import detect_sandbox_status
from app.security.url_validator import URLSecurityError, extract_and_validate_urls, validate_url
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation
from app.storage.database import Database, db as default_db
from app.workspace import WORKSPACE


class PolicyEffect(str, Enum):
    ALLOW = "ALLOW"
    ASK = "ASK"
    DENY = "DENY"


@dataclass(frozen=True)
class PolicyRule:
    """Contextual authorization rule evaluated across principal, session, service, capability, resource, and action."""

    rule_id: str
    effect: PolicyEffect
    reason: str
    owner_pattern: str = "*"
    session_pattern: str = "*"
    service_pattern: str = "*"
    capability_pattern: str = "*"
    resource_pattern: str = "*"
    action_pattern: str = "*"
    min_risk: RiskLevel | None = None

    def matches(
        self,
        *,
        owner_id: str,
        session_id: str,
        service: str,
        capability: str,
        resource: str,
        action: str,
        risk_level: RiskLevel,
    ) -> bool:
        if self.min_risk is not None and _RISK_ORDER[risk_level] < _RISK_ORDER[self.min_risk]:
            return False
        return (
            fnmatch.fnmatchcase(owner_id, self.owner_pattern)
            and fnmatch.fnmatchcase(session_id, self.session_pattern)
            and fnmatch.fnmatchcase(service, self.service_pattern)
            and fnmatch.fnmatchcase(capability, self.capability_pattern)
            and fnmatch.fnmatchcase(resource, self.resource_pattern)
            and fnmatch.fnmatchcase(action, self.action_pattern)
        )


_RISK_ORDER: dict[RiskLevel, int] = {
    RiskLevel.LOW: 0,
    RiskLevel.MEDIUM: 1,
    RiskLevel.HIGH: 2,
    RiskLevel.CRITICAL: 3,
}

# Known valid actions; any unrecognized action is denied by default
KNOWN_ACTIONS = frozenset({"read", "write", "execute", "dispatch", "analyze", "browse", "memory", "plan"})


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_approval: bool
    reason: str
    code: str = "allowed"
    effect: PolicyEffect = PolicyEffect.ALLOW
    matched_rule_id: str | None = None
    context: dict[str, Any] = field(default_factory=dict)


class PolicyEngine:
    """Validates every tool/agent invocation independently of model output using ALLOW / ASK / DENY."""

    def __init__(
        self,
        database: Database | None = None,
        workspace_root: Path | None = None,
        rules: list[PolicyRule] | None = None,
    ) -> None:
        self._db = database or default_db
        self._jail = WorkspaceJail(workspace_root or WORKSPACE)
        self._rules_lock = threading.RLock()
        self._rules: list[PolicyRule] = list(rules or [])

    def add_rule(self, rule: PolicyRule) -> None:
        with self._rules_lock:
            self._rules = [r for r in self._rules if r.rule_id != rule.rule_id]
            self._rules.append(rule)

    def remove_rule(self, rule_id: str) -> bool:
        with self._rules_lock:
            before = len(self._rules)
            self._rules = [r for r in self._rules if r.rule_id != rule_id]
            return len(self._rules) < before

    def list_rules(self) -> list[PolicyRule]:
        with self._rules_lock:
            return list(self._rules)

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
        session_id: str | None = None,
        service: str | None = None,
        capability: str | None = None,
        resource: str | None = None,
        action: str = "execute",
    ) -> PolicyDecision:
        eff_service = (service or tool_name or "").strip()
        eff_session = (session_id or "*").strip() or "*"
        eff_capability = (capability or tool_name or "").strip()
        eff_action = (action or "").strip().lower()
        eff_resource = (
            str(resource)
            if resource is not None
            else str(
                arguments.get("path")
                or arguments.get("file_path")
                or arguments.get("target_path")
                or arguments.get("url")
                or arguments.get("workspace")
                or "*"
            )
        )
        ctx_meta = {
            "owner_id": principal.owner_id,
            "session_id": eff_session,
            "service": eff_service,
            "capability": eff_capability,
            "resource": eff_resource[:200],
            "action": eff_action,
            "risk_level": risk_level.value,
        }

        # Layer 0: Deny-by-default on missing tool/service identity or unknown action
        if not eff_service or not eff_action or eff_action not in KNOWN_ACTIONS:
            decision = PolicyDecision(
                allowed=False,
                requires_approval=False,
                reason=f"Denied by default: invalid or unrecognized action '{eff_action}' for '{eff_service}'.",
                code="deny_by_default",
                effect=PolicyEffect.DENY,
                context=ctx_meta,
            )
            self._audit(principal, tool_name, decision, request_id)
            return decision

        # Layer 1: Authorization scope check (deny-by-default)
        if not required_scope or not principal.has_scope(required_scope):
            decision = PolicyDecision(
                allowed=False,
                requires_approval=False,
                reason=f"Principal '{principal.owner_id}' lacks scope '{required_scope}'.",
                code="forbidden_scope",
                effect=PolicyEffect.DENY,
                context=ctx_meta,
            )
            self._audit(principal, tool_name, decision, request_id)
            return decision

        # Layer 2: Explicit contextual DENY rules always win (cannot be bypassed by approval)
        with self._rules_lock:
            matched_rules = [
                r
                for r in self._rules
                if r.matches(
                    owner_id=principal.owner_id,
                    session_id=eff_session,
                    service=eff_service,
                    capability=eff_capability,
                    resource=eff_resource,
                    action=eff_action,
                    risk_level=risk_level,
                )
            ]

        for rule in matched_rules:
            if rule.effect == PolicyEffect.DENY:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=f"Denied by policy rule '{rule.rule_id}': {rule.reason}",
                    code="policy_denied",
                    effect=PolicyEffect.DENY,
                    matched_rule_id=rule.rule_id,
                    context=ctx_meta,
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        # Layer 3: Workspace path validation if any path/workspace argument is present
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
                        effect=PolicyEffect.DENY,
                        context=ctx_meta,
                    )
                    self._audit(principal, tool_name, decision, request_id)
                    return decision

        # Layer 4: URL / SSRF validation for browser or URL-bearing arguments
        if "url" in arguments and arguments["url"]:
            try:
                validate_url(str(arguments["url"]))
            except URLSecurityError as exc:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=str(exc),
                    code="ssrf_blocked",
                    effect=PolicyEffect.DENY,
                    context=ctx_meta,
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
                    effect=PolicyEffect.DENY,
                    context=ctx_meta,
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        # Layer 5: Unrestricted host execution gate (always blocked unless OS sandbox AND unrestricted flag are enabled)
        if arguments.get("unrestricted") is True or tool_name == "host_shell":
            sandbox = detect_sandbox_status()
            if not sandbox.os_sandbox_enforced or not sandbox.unrestricted_execution_enabled:
                decision = PolicyDecision(
                    allowed=False,
                    requires_approval=False,
                    reason=(
                        "Unrestricted host execution is disabled by policy; generated code must run "
                        "through the allowlisted container sandbox."
                    ),
                    code="sandbox_required",
                    effect=PolicyEffect.DENY,
                    context=ctx_meta,
                )
                self._audit(principal, tool_name, decision, request_id)
                return decision

        # Layer 6: Explicit contextual ASK rule or high/critical risk gate
        ask_rule = next((r for r in matched_rules if r.effect == PolicyEffect.ASK), None)
        if (ask_rule is not None or risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}) and not approval_granted:
            reason = (
                f"Approval required by rule '{ask_rule.rule_id}': {ask_rule.reason}"
                if ask_rule is not None
                else f"Tool '{tool_name}' carries {risk_level.value} risk and requires explicit user approval."
            )
            decision = PolicyDecision(
                allowed=False,
                requires_approval=True,
                reason=reason,
                code="approval_required",
                effect=PolicyEffect.ASK,
                matched_rule_id=ask_rule.rule_id if ask_rule is not None else None,
                context=ctx_meta,
            )
            self._audit(principal, tool_name, decision, request_id)
            return decision

        allow_rule = next((r for r in matched_rules if r.effect == PolicyEffect.ALLOW), None)
        decision = PolicyDecision(
            allowed=True,
            requires_approval=False,
            reason=(
                f"Allowed by rule '{allow_rule.rule_id}': {allow_rule.reason}"
                if allow_rule is not None
                else "Policy checks passed."
            ),
            code="allowed",
            effect=PolicyEffect.ALLOW,
            matched_rule_id=allow_rule.rule_id if allow_rule is not None else None,
            context=ctx_meta,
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
            details={
                "effect": decision.effect.value,
                "matched_rule_id": decision.matched_rule_id,
                "reason": decision.reason,
                "requires_approval": decision.requires_approval,
                "context": decision.context,
            },
        )


policy_engine = PolicyEngine()
