"""Structured DAG Task Planner converting complex intents into validated, budget-bounded execution plans."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from app.config import settings
from app.orchestration.tool_registry import ToolRegistry, tool_registry
from app.routing.intent_engine import IntentCategory, IntentDecision, RiskLevel, RoutingAction

if TYPE_CHECKING:
    from app.security.auth import Principal


class PlanValidationError(ValueError):
    """Raised when a DAG execution plan violates structural, capability, or budget invariants."""


@dataclass(frozen=True)
class DAGValidationSummary:
    step_count: int
    max_depth: int
    max_parallel_width: int
    execution_order: tuple[str, ...]


class PlanStep(BaseModel):
    step_id: str
    objective: str
    required_capabilities: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    assigned_agent_or_tool: str
    expected_result: str
    verification_condition: str
    timeout_seconds: float = 120.0
    risk_level: RiskLevel = RiskLevel.LOW
    idempotent: bool = True
    max_retries: int = 0


class ExecutionPlan(BaseModel):
    intent: IntentCategory
    action: RoutingAction
    confidence: float
    risk_level: RiskLevel
    requires_approval: bool
    bypass_planning: bool = False
    steps: list[PlanStep] = Field(default_factory=list)
    reason: str = ""
    clarification_question: str | None = None
    security_flags: list[str] = Field(default_factory=list)
    max_depth: int = 0
    budget_timeout_seconds: float = 300.0


class TaskPlanner:
    """Builds validated, depth- and budget-bounded DAG execution plans; bypasses planning for conversation/clarification."""

    def __init__(self, registry: ToolRegistry | None = None) -> None:
        self._registry = registry or tool_registry

    def build_plan(
        self,
        prompt: str,
        decision: IntentDecision,
        *,
        principal: Principal | None = None,
    ) -> ExecutionPlan:
        # Simple conversation, ambiguous, or unknown requests bypass multi-step planning completely
        if decision.intent in {
            IntentCategory.GENERAL_CONVERSATION,
            IntentCategory.AMBIGUOUS,
            IntentCategory.UNKNOWN,
        } or decision.action in {
            RoutingAction.DIRECT_REPLY,
            RoutingAction.CLARIFY,
            RoutingAction.SAFE_FALLBACK,
        }:
            return ExecutionPlan(
                intent=decision.intent,
                action=decision.action,
                confidence=decision.confidence,
                risk_level=decision.risk_level,
                requires_approval=decision.requires_approval,
                bypass_planning=True,
                steps=[],
                reason=decision.reason,
                clarification_question=decision.clarification_question,
                security_flags=list(decision.security_flags),
                max_depth=0,
                budget_timeout_seconds=settings.max_task_timeout_seconds,
            )

        steps: list[PlanStep] = []

        if decision.intent == IntentCategory.MULTI_STEP_TASK and len(decision.suggested_services) >= 2:
            # Build structured dependent DAG across matched services, with optional parallel gatherers
            gather_services = [s for s in decision.suggested_services if s in {"autogpt", "browser_use"}]
            build_services = [s for s in decision.suggested_services if s not in {"autogpt", "browser_use"}]

            gather_step_ids: list[str] = []
            step_num = 1
            for svc in gather_services:
                if not self._registry.has_tool(svc):
                    continue
                spec = self._registry.get(svc)
                sid = f"step_{step_num}"
                step_num += 1
                gather_step_ids.append(sid)
                steps.append(
                    PlanStep(
                        step_id=sid,
                        objective=f"Gather evidence/context using {svc} for: {prompt[:200]}",
                        required_capabilities=list(decision.required_capabilities),
                        dependencies=[],  # Independent gatherers can run in parallel
                        assigned_agent_or_tool=svc,
                        expected_result=spec.output_description,
                        verification_condition="success == True and non-empty result payload",
                        timeout_seconds=min(spec.timeout_seconds, settings.max_task_timeout_seconds),
                        risk_level=max([spec.risk_level, decision.risk_level], key=_risk_rank),
                        idempotent=spec.idempotent,
                        max_retries=1 if spec.idempotent else 0,
                    )
                )

            prev_deps = list(gather_step_ids)
            for svc in build_services:
                if not self._registry.has_tool(svc):
                    continue
                spec = self._registry.get(svc)
                sid = f"step_{step_num}"
                step_num += 1
                steps.append(
                    PlanStep(
                        step_id=sid,
                        objective=f"Execute {svc} stage using upstream findings for: {prompt[:200]}",
                        required_capabilities=list(decision.required_capabilities),
                        dependencies=prev_deps,
                        assigned_agent_or_tool=svc,
                        expected_result=spec.output_description,
                        verification_condition="success == True and valid structured output",
                        timeout_seconds=min(spec.timeout_seconds, settings.max_task_timeout_seconds),
                        risk_level=max([spec.risk_level, decision.risk_level], key=_risk_rank),
                        idempotent=spec.idempotent,
                        max_retries=1 if spec.idempotent else 0,
                    )
                )
                prev_deps = [sid]
        else:
            # Single-agent task -> single structured verifiable step
            for idx, svc in enumerate(decision.suggested_services[: settings.max_plan_steps], start=1):
                if not self._registry.has_tool(svc):
                    continue
                spec = self._registry.get(svc)
                step_risk = max([spec.risk_level, decision.risk_level], key=_risk_rank)
                steps.append(
                    PlanStep(
                        step_id=f"step_{idx}",
                        objective=f"Execute {decision.intent.value} via {svc}: {prompt[:200]}",
                        required_capabilities=list(decision.required_capabilities),
                        dependencies=[f"step_{idx - 1}"] if idx > 1 else [],
                        assigned_agent_or_tool=svc,
                        expected_result=spec.output_description,
                        verification_condition="success == True and non-empty verified result",
                        timeout_seconds=min(spec.timeout_seconds, settings.max_task_timeout_seconds),
                        risk_level=step_risk,
                        idempotent=spec.idempotent,
                        max_retries=1 if spec.idempotent else 0,
                    )
                )

        bounded_steps = steps[: settings.max_plan_steps]
        summary = self.validate_plan(bounded_steps, principal=principal)

        return ExecutionPlan(
            intent=decision.intent,
            action=decision.action,
            confidence=decision.confidence,
            risk_level=decision.risk_level,
            requires_approval=decision.requires_approval,
            bypass_planning=False,
            steps=bounded_steps,
            reason=decision.reason,
            clarification_question=decision.clarification_question,
            security_flags=list(decision.security_flags),
            max_depth=summary.max_depth,
            budget_timeout_seconds=settings.max_task_timeout_seconds,
        )

    def validate_plan(
        self,
        steps: list[PlanStep],
        *,
        principal: Principal | None = None,
        max_steps: int | None = None,
        max_depth: int | None = None,
        max_timeout_seconds: float | None = None,
        check_registry: bool = True,
    ) -> DAGValidationSummary:
        """Validate DAG structure, size, depth, registered capabilities, principal scopes, and resource budgets."""
        step_limit = max_steps if max_steps is not None else settings.max_plan_steps
        depth_limit = max_depth if max_depth is not None else settings.max_plan_depth
        timeout_limit = max_timeout_seconds if max_timeout_seconds is not None else settings.max_task_timeout_seconds

        if len(steps) > step_limit:
            raise PlanValidationError(f"Execution plan exceeds maximum step limit ({len(steps)} > {step_limit}).")

        by_id: dict[str, PlanStep] = {}
        for s in steps:
            if not s.step_id or not s.step_id.strip():
                raise PlanValidationError("Plan step is missing a non-empty step_id.")
            if s.step_id in by_id:
                raise PlanValidationError(f"Duplicate step_id detected in execution plan: '{s.step_id}'.")
            by_id[s.step_id] = s

        # Validate dependencies, capabilities, and per-step budgets
        for s in steps:
            if s.timeout_seconds <= 0 or s.timeout_seconds > timeout_limit:
                raise PlanValidationError(
                    f"Step '{s.step_id}' timeout ({s.timeout_seconds}s) violates budget (0 < t <= {timeout_limit}s)."
                )
            if s.max_retries < 0 or s.max_retries > 3:
                raise PlanValidationError(f"Step '{s.step_id}' max_retries ({s.max_retries}) exceeds allowed limit (0..3).")
            if not s.idempotent and s.max_retries > 0:
                raise PlanValidationError(f"Non-idempotent step '{s.step_id}' cannot configure automatic retries.")

            if check_registry:
                if not self._registry.has_tool(s.assigned_agent_or_tool):
                    raise PlanValidationError(
                        f"Step '{s.step_id}' references unregistered tool/agent '{s.assigned_agent_or_tool}'."
                    )
                spec = self._registry.get(s.assigned_agent_or_tool)
                if not spec.available:
                    raise PlanValidationError(
                        f"Step '{s.step_id}' references unavailable tool/agent '{s.assigned_agent_or_tool}'."
                    )
                if principal is not None:
                    missing = [perm for perm in spec.required_permissions if not principal.has_scope(perm)]
                    if missing:
                        raise PlanValidationError(
                            f"Principal '{principal.owner_id}' lacks required capability scope(s) {missing} for '{s.assigned_agent_or_tool}'."
                        )

            for dep in s.dependencies:
                if dep == s.step_id:
                    raise PlanValidationError(f"Self-dependency cycle detected at step '{s.step_id}'.")
                if dep not in by_id:
                    raise PlanValidationError(f"Step '{s.step_id}' depends on unknown step '{dep}'.")

        # Cycle detection + exact longest-path depth & topological ordering
        visiting: set[str] = set()
        depths: dict[str, int] = {}
        topo_order: list[str] = []

        def dfs(node: str) -> int:
            if node in visiting:
                raise PlanValidationError(f"Cycle detected in execution plan at '{node}'.")
            if node in depths:
                return depths[node]
            visiting.add(node)
            dep_depths = [dfs(d) for d in by_id[node].dependencies]
            visiting.remove(node)
            d_val = 1 + (max(dep_depths) if dep_depths else 0)
            depths[node] = d_val
            topo_order.append(node)
            return d_val

        for sid in by_id:
            dfs(sid)

        computed_depth = max(depths.values(), default=0)
        if computed_depth > depth_limit:
            raise PlanValidationError(
                f"Execution plan depth ({computed_depth}) exceeds maximum depth limit ({depth_limit})."
            )

        level_counts: dict[int, int] = {}
        for d in depths.values():
            level_counts[d] = level_counts.get(d, 0) + 1
        max_width = max(level_counts.values(), default=0)

        return DAGValidationSummary(
            step_count=len(steps),
            max_depth=computed_depth,
            max_parallel_width=max_width,
            execution_order=tuple(topo_order),
        )

    @staticmethod
    def _validate_dag(steps: list[PlanStep]) -> None:
        """Backward-compatible structural DAG validator (cycles, unknown deps, size, depth)."""
        TaskPlanner().validate_plan(steps, check_registry=False)


def _risk_rank(level: RiskLevel) -> int:
    return {
        RiskLevel.LOW: 0,
        RiskLevel.MEDIUM: 1,
        RiskLevel.HIGH: 2,
        RiskLevel.CRITICAL: 3,
    }[level]


task_planner = TaskPlanner()
