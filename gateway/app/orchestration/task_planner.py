"""Structured DAG Task Planner converting complex intents into verifiable execution plans."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.config import settings
from app.orchestration.tool_registry import ToolRegistry, tool_registry
from app.routing.intent_engine import IntentCategory, IntentDecision, RiskLevel, RoutingAction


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


class TaskPlanner:
    """Builds validated DAG execution plans; bypasses planning for simple conversation/clarification."""

    def __init__(self, registry: ToolRegistry | None = None) -> None:
        self._registry = registry or tool_registry

    def build_plan(self, prompt: str, decision: IntentDecision) -> ExecutionPlan:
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
                        dependencies=[],  # Independent gatherers can run in parallel!
                        assigned_agent_or_tool=svc,
                        expected_result=spec.output_description,
                        verification_condition="success == True and non-empty result payload",
                        timeout_seconds=spec.timeout_seconds,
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
                        timeout_seconds=spec.timeout_seconds,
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
                        timeout_seconds=spec.timeout_seconds,
                        risk_level=step_risk,
                        idempotent=spec.idempotent,
                        max_retries=1 if spec.idempotent else 0,
                    )
                )

        self._validate_dag(steps)

        return ExecutionPlan(
            intent=decision.intent,
            action=decision.action,
            confidence=decision.confidence,
            risk_level=decision.risk_level,
            requires_approval=decision.requires_approval,
            bypass_planning=False,
            steps=steps[: settings.max_plan_steps],
            reason=decision.reason,
            clarification_question=decision.clarification_question,
            security_flags=list(decision.security_flags),
        )

    @staticmethod
    def _validate_dag(steps: list[PlanStep]) -> None:
        ids = {s.step_id for s in steps}
        adj = {s.step_id: list(s.dependencies) for s in steps}
        for sid, deps in adj.items():
            for d in deps:
                if d not in ids:
                    raise ValueError(f"Step '{sid}' depends on unknown step '{d}'.")
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> None:
            if node in visiting:
                raise ValueError(f"Cycle detected in execution plan at '{node}'.")
            if node in visited:
                return
            visiting.add(node)
            for dep in adj[node]:
                dfs(dep)
            visiting.remove(node)
            visited.add(node)

        for sid in ids:
            dfs(sid)


def _risk_rank(level: RiskLevel) -> int:
    return {
        RiskLevel.LOW: 0,
        RiskLevel.MEDIUM: 1,
        RiskLevel.HIGH: 2,
        RiskLevel.CRITICAL: 3,
    }[level]


task_planner = TaskPlanner()
