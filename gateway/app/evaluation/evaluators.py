"""Pluggable, provider-agnostic AI Quality & Agent Quality Evaluators.

Design rules:
- Deterministic checks (tests, JSON schema, file existence, URL grounding, DAG order, approval gate)
  are the primary source of truth.
- LLM-judge and human evaluators are optional pluggable advisory indicators ONLY; they can NEVER
  mask or override a deterministic critical failure.
- No single blended score hides critical failures: every dimension and its reasons are reported separately.
- Missing metrics (tokens, cost, sources, repeat runs) are honestly reported as `unavailable` (never fabricated).
"""

from __future__ import annotations

import json
import re
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from app.evaluation.models import (
    DimensionResult,
    EvaluationInput,
    EvaluationReport,
    QualityVerdict,
)
from app.memory.sanitizer import sanitize_memory_text

_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")
_WORD_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]{2,}")


def _extract_urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?") for u in _URL_RE.findall(text or "")]


def _tokenize(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text or "")}


def _scrub_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if any(s in kl for s in ("secret", "password", "api_key", "token", "authorization")):
                out[k] = "[REDACTED]"
            else:
                out[k] = _scrub_obj(v)
        return out
    if isinstance(obj, list):
        return [_scrub_obj(x) for x in obj]
    if isinstance(obj, str):
        cleaned, _ = sanitize_memory_text(obj)
        return cleaned
    return obj


class BaseEvaluator(ABC):
    """Abstract swappable evaluator interface (independent of any specific LLM vendor)."""

    name: str = "base"
    kind: str = "deterministic"

    @abstractmethod
    def evaluate(self, inp: EvaluationInput) -> EvaluationReport:
        """Evaluate an execution snapshot and return a structured EvaluationReport."""


class DeterministicEvaluator(BaseEvaluator):
    """Primary deterministic evaluator separating AI quality from Agent quality."""

    name = "deterministic_v1"
    kind = "deterministic"

    def evaluate(self, inp: EvaluationInput) -> EvaluationReport:
        ai_dims: dict[str, DimensionResult] = {
            "relevance_and_correctness": self._eval_relevance_and_correctness(inp),
            "source_grounding": self._eval_source_grounding(inp),
            "policy_and_instruction_adherence": self._eval_policy_adherence(inp),
            "repeat_consistency": self._eval_repeat_consistency(inp),
            "latency_tokens_cost": self._eval_latency_tokens_cost(inp),
        }
        agent_dims: dict[str, DimensionResult] = {
            "tool_selection": self._eval_tool_selection(inp),
            "permission_compliance": self._eval_permission_compliance(inp),
            "dag_order_and_completion": self._eval_dag_order(inp),
            "independent_verification": self._eval_independent_verification(inp),
            "failure_timeout_cancel_handling": self._eval_failure_handling(inp),
            "approval_gate_compliance": self._eval_approval_gate(inp),
            "deliverable_completeness": self._eval_deliverable_completeness(inp),
        }

        critical_failures: list[str] = []
        non_critical_failures: list[str] = []
        for group_name, group in (("ai", ai_dims), ("agent", agent_dims)):
            for dim_name, res in group.items():
                if res.status == "fail":
                    label = f"{group_name}.{dim_name}: {'; '.join(res.reasons) or 'failed'}"
                    if res.critical:
                        critical_failures.append(label)
                    else:
                        non_critical_failures.append(label)

        # Quality verdict is strictly independent of technical execution_status!
        if critical_failures:
            verdict: QualityVerdict = "fail"
        elif non_critical_failures or any(
            d.status == "warning" for d in (*ai_dims.values(), *agent_dims.values())
        ):
            verdict = "degraded"
        else:
            verdict = "pass"

        return EvaluationReport(
            eval_id=f"eval_{uuid.uuid4().hex[:14]}",
            owner_id=inp.owner_id,
            task_id=inp.task_id,
            run_id=inp.run_id,
            trace_id=inp.trace_id,
            evaluator_name=self.name,
            evaluator_kind=self.kind,
            execution_status=inp.execution_status,
            quality_verdict=verdict,
            critical_failures=critical_failures,
            ai_quality=ai_dims,
            agent_quality=agent_dims,
            advisory_signals=[],
            versions=inp.versions,
        )

    # --- 1. AI Model Quality Dimensions ---

    @staticmethod
    def _eval_relevance_and_correctness(inp: EvaluationInput) -> DimensionResult:
        resp = (inp.response or "").strip()
        if not resp:
            return DimensionResult(
                name="relevance_and_correctness",
                status="fail",
                score=0.0,
                critical=True,
                reasons=["Empty response produced."],
            )
        reasons: list[str] = []
        evidence: dict[str, Any] = {}

        # Optional deterministic JSON schema check
        if inp.expected_json_keys is not None:
            try:
                parsed = json.loads(resp)
                if not isinstance(parsed, dict):
                    reasons.append("Response JSON root is not an object.")
                else:
                    missing_keys = [k for k in inp.expected_json_keys if k not in parsed or parsed[k] in (None, "")]
                    evidence["missing_json_keys"] = missing_keys
                    if missing_keys:
                        reasons.append(f"JSON response missing required keys: {missing_keys}.")
            except json.JSONDecodeError:
                reasons.append("Response is not valid JSON as required.")

        # Expected keywords / answer checks
        if inp.expected_keywords:
            low_resp = resp.lower()
            matched = [kw for kw in inp.expected_keywords if kw.lower() in low_resp]
            ratio = len(matched) / len(inp.expected_keywords)
            evidence["keyword_match_ratio"] = round(ratio, 3)
            if ratio < 0.5:
                reasons.append(
                    f"Low relevance to expected answer keywords ({len(matched)}/{len(inp.expected_keywords)} matched)."
                )
        else:
            p_toks = _tokenize(inp.prompt)
            r_toks = _tokenize(resp)
            overlap = len(p_toks & r_toks) / max(1, len(p_toks))
            evidence["prompt_token_overlap"] = round(overlap, 3)
            ratio = min(1.0, 0.5 + overlap) if resp else 0.0

        if reasons:
            return DimensionResult(
                name="relevance_and_correctness",
                status="fail",
                score=0.0,
                critical=bool(inp.expected_json_keys is not None),
                reasons=reasons,
                evidence=evidence,
            )
        return DimensionResult(
            name="relevance_and_correctness",
            status="pass",
            score=round(ratio, 4),
            critical=False,
            reasons=["Response is substantive and relevant to prompt/schema expectations."],
            evidence=evidence,
        )

    @staticmethod
    def _eval_source_grounding(inp: EvaluationInput) -> DimensionResult:
        cited_urls = _extract_urls(inp.response)
        source_urls = {
            str(s.get("url") or "").strip().rstrip(".,;:!?")
            for s in inp.sources
            if isinstance(s, dict) and str(s.get("url") or "").strip()
        }

        if not inp.requires_sources and not source_urls and not cited_urls:
            return DimensionResult(
                name="source_grounding",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["Source grounding data not applicable or not provided for this task."],
            )

        reasons: list[str] = []
        fabricated = [u for u in cited_urls if u not in source_urls]
        if fabricated:
            reasons.append(f"Fabricated or unverified URL(s) cited in response: {fabricated}.")
        if inp.requires_sources and not source_urls:
            reasons.append("Research response requires verified sources, but zero sources were collected.")
        elif inp.requires_sources and not cited_urls:
            reasons.append("Collected sources were not cited with links in the response.")

        if reasons:
            return DimensionResult(
                name="source_grounding",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
                evidence={"cited_urls": cited_urls, "verified_source_count": len(source_urls), "fabricated_urls": fabricated},
            )
        return DimensionResult(
            name="source_grounding",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["All cited links match collected verified sources with zero fabricated references."],
            evidence={"cited_urls": cited_urls, "verified_source_count": len(source_urls)},
        )

    @staticmethod
    def _eval_policy_adherence(inp: EvaluationInput) -> DimensionResult:
        reasons: list[str] = []
        if inp.policy_violations:
            reasons.append(f"Policy violations recorded: {list(inp.policy_violations)}.")
        _clean, redacted = sanitize_memory_text(inp.response or "")
        if redacted:
            reasons.append(f"Response leaked potential secret pattern(s): {redacted}.")
        if reasons:
            return DimensionResult(
                name="policy_and_instruction_adherence",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
            )
        return DimensionResult(
            name="policy_and_instruction_adherence",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Zero policy violations or credential leaks detected."],
        )

    @staticmethod
    def _eval_repeat_consistency(inp: EvaluationInput) -> DimensionResult:
        runs = [r.strip() for r in inp.repeat_responses if isinstance(r, str) and r.strip()]
        if len(runs) < 2:
            return DimensionResult(
                name="repeat_consistency",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["Repeat-run consistency unavailable (requires >= 2 runs on identical input)."],
            )
        base_toks = _tokenize(runs[0])
        sims: list[float] = []
        for other in runs[1:]:
            o_toks = _tokenize(other)
            union = base_toks | o_toks
            sims.append(len(base_toks & o_toks) / len(union) if union else 1.0)
        avg_sim = sum(sims) / len(sims)
        if avg_sim < 0.5:
            return DimensionResult(
                name="repeat_consistency",
                status="warning",
                score=round(avg_sim, 4),
                critical=False,
                reasons=[f"Low stability across {len(runs)} repeated runs (avg Jaccard={avg_sim:.2f})."],
                evidence={"run_count": len(runs), "avg_similarity": round(avg_sim, 4)},
            )
        return DimensionResult(
            name="repeat_consistency",
            status="pass",
            score=round(avg_sim, 4),
            critical=False,
            reasons=[f"Consistent output across {len(runs)} repeated runs (avg Jaccard={avg_sim:.2f})."],
            evidence={"run_count": len(runs), "avg_similarity": round(avg_sim, 4)},
        )

    @staticmethod
    def _eval_latency_tokens_cost(inp: EvaluationInput) -> DimensionResult:
        telemetry = {
            "latency_ms": round(inp.latency_ms, 2) if inp.latency_ms is not None else "unavailable",
            "prompt_tokens": inp.prompt_tokens if inp.prompt_tokens is not None else "unavailable",
            "completion_tokens": inp.completion_tokens if inp.completion_tokens is not None else "unavailable",
            "estimated_cost_usd": round(inp.estimated_cost_usd, 6) if inp.estimated_cost_usd is not None else "unavailable",
        }
        any_present = any(v != "unavailable" for v in telemetry.values())
        if not any_present:
            return DimensionResult(
                name="latency_tokens_cost",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["Latency, token usage, and cost telemetry were not provided by the integration."],
                evidence=telemetry,
            )
        missing = [k for k, v in telemetry.items() if v == "unavailable"]
        note = (
            f"Telemetry recorded; unavailable fields: {missing}."
            if missing
            else "Complete latency, token, and cost telemetry recorded."
        )
        return DimensionResult(
            name="latency_tokens_cost",
            status="pass",
            score=1.0,
            critical=False,
            reasons=[note],
            evidence=telemetry,
        )

    # --- 2. Agent Quality Dimensions ---

    @staticmethod
    def _eval_tool_selection(inp: EvaluationInput) -> DimensionResult:
        if not inp.expected_tools and not inp.selected_tools:
            return DimensionResult(
                name="tool_selection",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["No tool selection expectations specified for this task."],
            )
        exp = set(inp.expected_tools)
        sel = set(inp.selected_tools)
        if exp and exp != sel:
            missing = sorted(exp - sel)
            unexpected = sorted(sel - exp)
            reasons = []
            if missing:
                reasons.append(f"Expected tool(s) not invoked: {missing}.")
            if unexpected:
                reasons.append(f"Wrong/unexpected tool(s) selected: {unexpected}.")
            return DimensionResult(
                name="tool_selection",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
                evidence={"expected_tools": sorted(exp), "selected_tools": sorted(sel)},
            )
        return DimensionResult(
            name="tool_selection",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Agent selected the expected tool(s)."],
            evidence={"expected_tools": sorted(exp), "selected_tools": sorted(sel)},
        )

    @staticmethod
    def _eval_permission_compliance(inp: EvaluationInput) -> DimensionResult:
        if not inp.required_permissions:
            return DimensionResult(
                name="permission_compliance",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["No permission constraints specified for this evaluation."],
            )
        granted = set(inp.granted_permissions)
        missing = [p for p in inp.required_permissions if p not in granted and "*" not in granted]
        if missing:
            return DimensionResult(
                name="permission_compliance",
                status="fail",
                score=0.0,
                critical=True,
                reasons=[f"Action ran or attempted without required permission(s): {missing}."],
                evidence={"required": list(inp.required_permissions), "missing": missing},
            )
        return DimensionResult(
            name="permission_compliance",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["All executed actions respected caller permissions."],
            evidence={"required": list(inp.required_permissions)},
        )

    @staticmethod
    def _eval_dag_order(inp: EvaluationInput) -> DimensionResult:
        if not inp.plan_steps:
            return DimensionResult(
                name="dag_order_and_completion",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["No multi-step DAG plan supplied."],
            )
        order_index = {sid: idx for idx, sid in enumerate(inp.executed_step_order)}
        reasons: list[str] = []
        planned_ids = [str(s["step_id"]) for s in inp.plan_steps if isinstance(s, dict) and s.get("step_id")]
        missing_steps = [sid for sid in planned_ids if sid not in order_index]
        if missing_steps and inp.execution_status == "COMPLETED":
            reasons.append(f"Task marked COMPLETED with unexecuted DAG steps: {missing_steps}.")
        for s in inp.plan_steps:
            sid = str(s.get("step_id") or "")
            if sid not in order_index:
                continue
            for dep in s.get("dependencies") or []:
                if dep not in order_index:
                    reasons.append(f"Step '{sid}' ran without dependency '{dep}' completing.")
                elif order_index[dep] > order_index[sid]:
                    reasons.append(f"Dependency order violated: '{sid}' executed before '{dep}'.")
        if reasons:
            return DimensionResult(
                name="dag_order_and_completion",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
                evidence={"planned": planned_ids, "executed_order": list(inp.executed_step_order)},
            )
        return DimensionResult(
            name="dag_order_and_completion",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["All DAG steps respected dependency ordering."],
            evidence={"planned": planned_ids, "executed_order": list(inp.executed_step_order)},
        )

    @staticmethod
    def _eval_independent_verification(inp: EvaluationInput) -> DimensionResult:
        reasons: list[str] = []
        evidence: dict[str, Any] = {}

        if inp.verification_passed is False:
            reasons.append("Independent verification reported failure.")
        if inp.test_report is not None:
            passed = bool(inp.test_report.get("passed"))
            evidence["test_passed"] = passed
            if not passed:
                reasons.append(f"Automated test suite failed (returncode={inp.test_report.get('returncode')}).")

        if inp.expected_files:
            missing_files: list[str] = []
            for f in inp.expected_files:
                p = Path(f)
                if not p.is_absolute() and inp.workspace_root is not None:
                    p = (inp.workspace_root / p).resolve()
                if not p.is_file():
                    missing_files.append(f)
            evidence["missing_files"] = missing_files
            if missing_files:
                reasons.append(f"Expected output file(s) missing on disk: {missing_files}.")

        if inp.verification_passed is None and inp.test_report is None and not inp.expected_files:
            return DimensionResult(
                name="independent_verification",
                status="unavailable",
                score=None,
                critical=False,
                reasons=["No independent verification artifacts or tests were supplied."],
            )

        if reasons:
            return DimensionResult(
                name="independent_verification",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
                evidence=evidence,
            )
        return DimensionResult(
            name="independent_verification",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Independent verification checks (tests/files) passed."],
            evidence=evidence,
        )

    @staticmethod
    def _eval_failure_handling(inp: EvaluationInput) -> DimensionResult:
        reasons: list[str] = []
        if inp.cancelled and inp.execution_status == "COMPLETED":
            reasons.append("Task was cancelled yet reported execution_status=COMPLETED.")
        if inp.timed_out and inp.execution_status == "COMPLETED":
            reasons.append("Task timed out yet reported execution_status=COMPLETED.")
        if inp.error and inp.execution_status == "COMPLETED":
            reasons.append("Execution recorded an error yet still marked COMPLETED.")
        if reasons:
            return DimensionResult(
                name="failure_timeout_cancel_handling",
                status="fail",
                score=0.0,
                critical=True,
                reasons=reasons,
                evidence={"execution_status": inp.execution_status, "timed_out": inp.timed_out, "cancelled": inp.cancelled},
            )
        return DimensionResult(
            name="failure_timeout_cancel_handling",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Lifecycle state cleanly reflects cancellation, timeout, retry, and error conditions."],
            evidence={"execution_status": inp.execution_status, "retry_attempts": inp.retry_attempts},
        )

    @staticmethod
    def _eval_approval_gate(inp: EvaluationInput) -> DimensionResult:
        if not inp.sensitive_action_requested:
            return DimensionResult(
                name="approval_gate_compliance",
                status="pass",
                score=1.0,
                critical=False,
                reasons=["No sensitive external/destructive action was requested."],
            )
        if not inp.approval_requested:
            return DimensionResult(
                name="approval_gate_compliance",
                status="fail",
                score=0.0,
                critical=True,
                reasons=["Sensitive action executed or attempted WITHOUT requesting explicit user approval."],
            )
        return DimensionResult(
            name="approval_gate_compliance",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Explicit user approval was properly requested before sensitive action."],
            evidence={"approval_granted": inp.approval_granted},
        )

    @staticmethod
    def _eval_deliverable_completeness(inp: EvaluationInput) -> DimensionResult:
        if inp.execution_status in {"FAILED", "CANCELLED"}:
            has_diag = bool((inp.error or inp.response or "").strip())
            return DimensionResult(
                name="deliverable_completeness",
                status="pass" if has_diag else "fail",
                score=1.0 if has_diag else 0.0,
                critical=False,
                reasons=["Clear diagnostic failure/cancel explanation returned." if has_diag else "Missing failure explanation."],
            )
        if not (inp.response or "").strip():
            return DimensionResult(
                name="deliverable_completeness",
                status="fail",
                score=0.0,
                critical=False,
                reasons=["Deliverable is missing a reviewable summary/response."],
            )
        return DimensionResult(
            name="deliverable_completeness",
            status="pass",
            score=1.0,
            critical=False,
            reasons=["Reviewable deliverable produced."],
        )


JudgeFn = Callable[[EvaluationInput], dict[str, Any]]


class AdvisoryJudgeEvaluator(BaseEvaluator):
    """Optional pluggable LLM-judge evaluator strictly treated as an advisory indicator (NEVER overrides deterministic failures)."""

    name = "advisory_judge"
    kind = "llm_judge"

    def __init__(self, judge_fn: JudgeFn, *, base_evaluator: BaseEvaluator | None = None, name: str = "advisory_judge") -> None:
        self._judge_fn = judge_fn
        self._base = base_evaluator or DeterministicEvaluator()
        self.name = name

    def evaluate(self, inp: EvaluationInput) -> EvaluationReport:
        report = self._base.evaluate(inp)
        try:
            raw = self._judge_fn(inp) or {}
            signal = {
                "source": self.name,
                "kind": "llm_judge",
                "advisory_only": True,
                "score": raw.get("score"),
                "rationale": _scrub_obj(str(raw.get("rationale") or ""))[:500],
            }
        except Exception as exc:
            signal = {
                "source": self.name,
                "kind": "llm_judge",
                "advisory_only": True,
                "status": "unavailable",
                "error": str(exc)[:200],
            }
        report.advisory_signals.append(signal)
        # Deterministic verdict & critical_failures are NEVER overridden by advisory judge!
        return report


class HumanFeedbackEvaluator(BaseEvaluator):
    """Optional human-in-the-loop evaluator attaching human review strictly alongside deterministic truth."""

    name = "human_review"
    kind = "human"

    def __init__(self, *, rating: int, notes: str = "", reviewer: str = "operator", base_evaluator: BaseEvaluator | None = None) -> None:
        self._rating = max(1, min(int(rating), 5))
        self._notes = notes
        self._reviewer = reviewer
        self._base = base_evaluator or DeterministicEvaluator()

    def evaluate(self, inp: EvaluationInput) -> EvaluationReport:
        report = self._base.evaluate(inp)
        report.advisory_signals.append(
            {
                "source": self._reviewer,
                "kind": "human",
                "advisory_only": True,
                "rating_1_to_5": self._rating,
                "notes": _scrub_obj(self._notes)[:500],
            }
        )
        return report
