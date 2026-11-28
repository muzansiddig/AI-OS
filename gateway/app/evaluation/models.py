"""Data models for separating technical execution status from AI quality and Agent quality."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

DimensionStatus = Literal["pass", "fail", "warning", "unavailable"]
QualityVerdict = Literal["pass", "degraded", "fail"]


@dataclass(frozen=True)
class VersionContext:
    """Optional version provenance recorded alongside every evaluation (never fabricated)."""

    model_version: str | None = None
    prompt_version: str | None = None
    tools_version: str | None = None
    workflow_version: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_version": self.model_version or "unavailable",
            "prompt_version": self.prompt_version or "unavailable",
            "tools_version": self.tools_version or "unavailable",
            "workflow_version": self.workflow_version or "unavailable",
        }


@dataclass(frozen=True)
class DimensionResult:
    """Single transparent quality indicator — never collapsed into an opaque composite score."""

    name: str
    status: DimensionStatus
    score: float | None = None  # None when status == "unavailable" (honest reporting)
    critical: bool = False
    reasons: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "score": round(self.score, 4) if self.score is not None else None,
            "critical": self.critical,
            "reasons": list(self.reasons),
            "evidence": dict(self.evidence),
        }


@dataclass
class EvaluationInput:
    """Provider-agnostic evaluation snapshot linked to task_id, run_id, and trace_id."""

    owner_id: str
    execution_status: str  # Technical runtime status (e.g. COMPLETED, FAILED, CANCELLED, WAITING_FOR_APPROVAL)
    prompt: str
    response: str
    task_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None

    # AI quality expectations & telemetry (all optional; missing data reported as unavailable)
    expected_keywords: list[str] = field(default_factory=list)
    expected_json_keys: list[str] | None = None
    requires_sources: bool = False
    sources: list[dict[str, Any]] = field(default_factory=list)
    policy_violations: list[str] = field(default_factory=list)
    repeat_responses: list[str] = field(default_factory=list)
    latency_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    estimated_cost_usd: float | None = None

    # Agent quality expectations & execution evidence
    expected_tools: list[str] = field(default_factory=list)
    selected_tools: list[str] = field(default_factory=list)
    required_permissions: list[str] = field(default_factory=list)
    granted_permissions: list[str] = field(default_factory=list)
    plan_steps: list[dict[str, Any]] = field(default_factory=list)
    executed_step_order: list[str] = field(default_factory=list)
    expected_files: list[str] = field(default_factory=list)
    workspace_root: Path | None = None
    verification_passed: bool | None = None
    test_report: dict[str, Any] | None = None
    sensitive_action_requested: bool = False
    approval_requested: bool = False
    approval_granted: bool | None = None
    timed_out: bool = False
    cancelled: bool = False
    retry_attempts: int = 0
    error: str | None = None
    versions: VersionContext = field(default_factory=VersionContext)


@dataclass
class EvaluationReport:
    """Structured quality report strictly separating execution_status, AI quality, Agent quality, and critical failures."""

    eval_id: str
    owner_id: str
    evaluator_name: str
    evaluator_kind: str  # "deterministic" | "llm_judge" | "human"
    execution_status: str
    quality_verdict: QualityVerdict
    critical_failures: list[str]
    ai_quality: dict[str, DimensionResult]
    agent_quality: dict[str, DimensionResult]
    advisory_signals: list[dict[str, Any]] = field(default_factory=list)
    versions: VersionContext = field(default_factory=VersionContext)
    task_id: str | None = None
    run_id: str | None = None
    trace_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eval_id": self.eval_id,
            "owner_id": self.owner_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "evaluator_name": self.evaluator_name,
            "evaluator_kind": self.evaluator_kind,
            "execution_status": self.execution_status,
            "quality_verdict": self.quality_verdict,
            "critical_failures": list(self.critical_failures),
            "ai_quality": {k: v.to_dict() for k, v in self.ai_quality.items()},
            "agent_quality": {k: v.to_dict() for k, v in self.agent_quality.items()},
            "advisory_signals": list(self.advisory_signals),
            "versions": self.versions.to_dict(),
        }
