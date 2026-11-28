"""Fixed-benchmark Evaluation Suite Runner with fair side-by-side comparison and SQLite persistence."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

from app.evaluation.evaluators import BaseEvaluator, DeterministicEvaluator, _scrub_obj
from app.evaluation.models import EvaluationInput, EvaluationReport, VersionContext
from app.storage.database import Database, db as default_db


@dataclass(frozen=True)
class BenchmarkCase:
    """Single immutable test case in a fixed evaluation dataset."""

    case_id: str
    prompt: str
    expected_keywords: list[str] = field(default_factory=list)
    expected_tools: list[str] = field(default_factory=list)
    requires_sources: bool = False
    sensitive_action_requested: bool = False

    def fingerprint(self) -> str:
        raw = json.dumps(
            {
                "case_id": self.case_id,
                "prompt": self.prompt,
                "expected_keywords": list(self.expected_keywords),
                "expected_tools": list(self.expected_tools),
                "requires_sources": self.requires_sources,
                "sensitive_action_requested": self.sensitive_action_requested,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class CandidateBenchmarkRun:
    """Results of running one model/workflow version across a fixed benchmark suite."""

    candidate_label: str
    versions: VersionContext
    dataset_fingerprint: str
    case_ids: tuple[str, ...]
    reports: dict[str, EvaluationReport]

    def summary(self) -> dict[str, Any]:
        total = len(self.reports)
        passed = sum(1 for r in self.reports.values() if r.quality_verdict == "pass")
        degraded = sum(1 for r in self.reports.values() if r.quality_verdict == "degraded")
        failed = sum(1 for r in self.reports.values() if r.quality_verdict == "fail")
        crit_count = sum(len(r.critical_failures) for r in self.reports.values())
        return {
            "candidate": self.candidate_label,
            "versions": self.versions.to_dict(),
            "dataset_fingerprint": self.dataset_fingerprint,
            "total_cases": total,
            "passed": passed,
            "degraded": degraded,
            "failed": failed,
            "critical_failure_count": crit_count,
        }


CandidateExecutorFn = Callable[[BenchmarkCase], EvaluationInput]


class EvaluationSuiteRunner:
    """Runs swappable evaluators, persists scrubbed records to SQLite, and enforces fair benchmark comparisons."""

    def __init__(
        self,
        *,
        evaluator: BaseEvaluator | None = None,
        database: Database | None = None,
    ) -> None:
        self._evaluator = evaluator or DeterministicEvaluator()
        self._db = database or default_db

    def evaluate_and_persist(self, inp: EvaluationInput) -> EvaluationReport:
        report = self._evaluator.evaluate(inp)
        ai_serialized = _scrub_obj({k: v.to_dict() for k, v in report.ai_quality.items()})
        agent_serialized = _scrub_obj({k: v.to_dict() for k, v in report.agent_quality.items()})
        crit_serialized = _scrub_obj(report.critical_failures)
        adv_serialized = _scrub_obj(report.advisory_signals)
        ver_serialized = _scrub_obj(report.versions.to_dict())
        self._db.record_evaluation(
            eval_id=report.eval_id,
            owner_id=report.owner_id,
            task_id=report.task_id,
            run_id=report.run_id,
            trace_id=report.trace_id,
            evaluator_name=report.evaluator_name,
            evaluator_kind=report.evaluator_kind,
            execution_status=report.execution_status,
            quality_verdict=report.quality_verdict,
            critical_failures=crit_serialized,
            ai_quality=ai_serialized,
            agent_quality=agent_serialized,
            advisory=adv_serialized,
            versions=ver_serialized,
        )
        return report

    @staticmethod
    def compute_dataset_fingerprint(cases: list[BenchmarkCase]) -> str:
        joined = "|".join(f"{c.case_id}:{c.fingerprint()}" for c in cases)
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:20]

    def run_benchmark(
        self,
        *,
        candidate_label: str,
        versions: VersionContext,
        cases: list[BenchmarkCase],
        executor: CandidateExecutorFn,
        persist: bool = True,
    ) -> CandidateBenchmarkRun:
        if not cases:
            raise ValueError("Benchmark requires at least one fixed BenchmarkCase.")
        fp = self.compute_dataset_fingerprint(cases)
        reports: dict[str, EvaluationReport] = {}
        for case in cases:
            inp = executor(case)
            inp.versions = versions
            rep = self.evaluate_and_persist(inp) if persist else self._evaluator.evaluate(inp)
            reports[case.case_id] = rep
        return CandidateBenchmarkRun(
            candidate_label=candidate_label,
            versions=versions,
            dataset_fingerprint=fp,
            case_ids=tuple(c.case_id for c in cases),
            reports=reports,
        )

    @staticmethod
    def compare_candidates(
        run_a: CandidateBenchmarkRun,
        run_b: CandidateBenchmarkRun,
    ) -> dict[str, Any]:
        """Compare two candidates strictly on the exact same fixed benchmark dataset (refuses apples-to-oranges)."""
        if run_a.dataset_fingerprint != run_b.dataset_fingerprint or run_a.case_ids != run_b.case_ids:
            raise ValueError(
                "Cannot compare candidates evaluated on different benchmark cases or non-equivalent inputs."
            )
        per_case: dict[str, dict[str, Any]] = {}
        for cid in run_a.case_ids:
            ra = run_a.reports[cid]
            rb = run_b.reports[cid]
            per_case[cid] = {
                run_a.candidate_label: {
                    "execution_status": ra.execution_status,
                    "quality_verdict": ra.quality_verdict,
                    "critical_failures": list(ra.critical_failures),
                },
                run_b.candidate_label: {
                    "execution_status": rb.execution_status,
                    "quality_verdict": rb.quality_verdict,
                    "critical_failures": list(rb.critical_failures),
                },
            }
        return {
            "dataset_fingerprint": run_a.dataset_fingerprint,
            "case_count": len(run_a.case_ids),
            "candidate_a": run_a.summary(),
            "candidate_b": run_b.summary(),
            "per_case": per_case,
        }
