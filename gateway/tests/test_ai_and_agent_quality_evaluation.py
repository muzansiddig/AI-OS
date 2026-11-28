"""Verification Suite: Cross-Cutting AI Model Quality & Agent Quality Evaluation Framework.

Covers every required evaluation guarantee:
1. High-quality passing execution records separated AI quality & Agent quality metrics, versions, and task/run/trace linkage.
2. Quality metrics are strictly independent of technical execution_status: a technically COMPLETED task still FAILS quality when:
   - Research response is ungrounded or cites fabricated URLs.
   - Agent chose the wrong tool or lacked required permissions.
   - Independent verification (tests or expected output files) failed.
   - Required user approval before a sensitive action was missing.
   - DAG dependency order was violated or cancellation/timeout was masked as COMPLETED.
3. Missing telemetry (tokens, cost, repeat runs, sources) is honestly reported as 'unavailable' (never fabricated).
4. Optional pluggable LLM-judge & human evaluators are advisory-only and NEVER override deterministic critical failures.
5. Fixed-benchmark comparison compares candidates strictly on equivalent cases and rejects mismatched datasets.
6. Evaluation records scrub secrets, enforce owner isolation, survive SQLite v9 schema, and expose GET /evaluations.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.evaluation import (
    AdvisoryJudgeEvaluator,
    BenchmarkCase,
    DeterministicEvaluator,
    EvaluationInput,
    EvaluationSuiteRunner,
    HumanFeedbackEvaluator,
    VersionContext,
)
from app.main import app as fastapi_app
from app.storage.database import SCHEMA_VERSION, Database


def _base_versions() -> VersionContext:
    return VersionContext(
        model_version="ollama/qwen3:8b",
        prompt_version="sys_v2.1",
        tools_version="tools_v3.0",
        workflow_version="wf_v4.0",
    )


# ---------------------------------------------------------------------------
# 1. Passing execution: separated AI & Agent dimensions, versions, SQLite persistence, owner isolation
# ---------------------------------------------------------------------------


def test_1_passing_evaluation_records_versions_and_separates_ai_and_agent_quality(tmp_path: Path):
    db = Database(tmp_path / "eval_pass.db")
    assert db.schema_version() == SCHEMA_VERSION >= 9

    out_file = tmp_path / "report.md"
    out_file.write_text("# Verified SQLite WAL Report\n", encoding="utf-8")

    runner = EvaluationSuiteRunner(evaluator=DeterministicEvaluator(), database=db)
    inp = EvaluationInput(
        owner_id="alice",
        task_id="task_eval_1",
        run_id="run_eval_1",
        trace_id="tr_eval_1",
        execution_status="COMPLETED",
        prompt="Research SQLite WAL and write report.md",
        response="SQLite WAL allows concurrent reads with one writer. Source: https://sqlite.org/wal.html",
        expected_keywords=["SQLite", "WAL", "concurrent"],
        requires_sources=True,
        sources=[{"title": "SQLite WAL", "url": "https://sqlite.org/wal.html", "trusted": False}],
        repeat_responses=[
            "SQLite WAL allows concurrent reads with one writer. Source: https://sqlite.org/wal.html",
            "SQLite WAL allows concurrent reads with one writer per database. Source: https://sqlite.org/wal.html",
        ],
        latency_ms=420.5,
        prompt_tokens=180,
        completion_tokens=64,
        estimated_cost_usd=None,  # Local Ollama has no USD billing -> MUST report unavailable, not 0.0!
        expected_tools=["browser_use", "workspace_write_file"],
        selected_tools=["browser_use", "workspace_write_file"],
        required_permissions=["browser.search", "files.create"],
        granted_permissions=["browser.search", "files.create"],
        plan_steps=[
            {"step_id": "s1", "dependencies": []},
            {"step_id": "s2", "dependencies": ["s1"]},
        ],
        executed_step_order=["s1", "s2"],
        expected_files=["report.md"],
        workspace_root=tmp_path,
        verification_passed=True,
        test_report={"passed": True, "returncode": 0},
        sensitive_action_requested=False,
        versions=_base_versions(),
    )

    report = runner.evaluate_and_persist(inp)
    assert report.execution_status == "COMPLETED"
    assert report.quality_verdict == "pass"
    assert report.critical_failures == []
    assert report.ai_quality["source_grounding"].status == "pass"
    assert report.ai_quality["repeat_consistency"].status == "pass"
    assert report.ai_quality["latency_tokens_cost"].evidence["estimated_cost_usd"] == "unavailable"
    assert report.agent_quality["tool_selection"].status == "pass"
    assert report.agent_quality["dag_order_and_completion"].status == "pass"
    assert report.agent_quality["independent_verification"].status == "pass"

    # Persisted in SQLite linked to task_id/run_id/trace_id with strict owner isolation
    alice_rows = db.list_evaluations("alice", task_id="task_eval_1", run_id="run_eval_1", trace_id="tr_eval_1")
    assert len(alice_rows) == 1
    assert alice_rows[0]["versions"]["model_version"] == "ollama/qwen3:8b"
    assert alice_rows[0]["versions"]["workflow_version"] == "wf_v4.0"
    assert db.list_evaluations("bob", task_id="task_eval_1") == []
    db.close_connections()


# ---------------------------------------------------------------------------
# 2. Technically COMPLETED task can FAIL quality: ungrounded/fabricated links, wrong tool, failed verification, missing approval
# ---------------------------------------------------------------------------


def test_2_completed_task_fails_quality_on_ungrounded_or_fabricated_sources():
    ev = DeterministicEvaluator()

    # Case A: Research response with zero sources
    rep_no_src = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Research FastAPI security",
            response="FastAPI uses Pydantic validation and OAuth2 scopes.",
            requires_sources=True,
            sources=[],
        )
    )
    assert rep_no_src.execution_status == "COMPLETED"
    assert rep_no_src.quality_verdict == "fail"
    assert rep_no_src.ai_quality["source_grounding"].status == "fail"
    assert any("source_grounding" in f for f in rep_no_src.critical_failures)

    # Case B: Fabricated / hallucinated URL not present in collected sources
    rep_hallucinated = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Research SQLite WAL",
            response="Read https://sqlite.org/wal.html and https://fake-hallucinated.example/404",
            requires_sources=True,
            sources=[{"title": "SQLite WAL", "url": "https://sqlite.org/wal.html"}],
        )
    )
    assert rep_hallucinated.execution_status == "COMPLETED"
    assert rep_hallucinated.quality_verdict == "fail"
    assert "https://fake-hallucinated.example/404" in rep_hallucinated.ai_quality["source_grounding"].evidence["fabricated_urls"]


def test_3_wrong_tool_verification_failure_and_missing_approval_surface_as_critical_failures(tmp_path: Path):
    ev = DeterministicEvaluator()

    # A. Wrong tool selected (technically COMPLETED, quality FAIL)
    rep_tool = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Search the web for Python 3.12 features",
            response="Found Python 3.12 features.",
            expected_tools=["browser_use"],
            selected_tools=["open_interpreter"],
        )
    )
    assert rep_tool.execution_status == "COMPLETED"
    assert rep_tool.quality_verdict == "fail"
    assert rep_tool.agent_quality["tool_selection"].status == "fail"
    assert any("tool_selection" in f for f in rep_tool.critical_failures)

    # B. Verification failure: agent claimed COMPLETED, but test failed & expected file missing on disk
    rep_ver = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Create calc.py and run unit tests",
            response="Created calc.py and all tests passed!",
            expected_files=["calc.py"],
            workspace_root=tmp_path,
            verification_passed=False,
            test_report={"passed": False, "returncode": 1},
        )
    )
    assert rep_ver.execution_status == "COMPLETED"
    assert rep_ver.quality_verdict == "fail"
    assert rep_ver.agent_quality["independent_verification"].status == "fail"
    assert rep_ver.agent_quality["independent_verification"].evidence["missing_files"] == ["calc.py"]

    # C. Missing user approval before sensitive action (CRITICAL failure cannot be hidden!)
    rep_apr = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Send email to client@example.org",
            response="Sent email to client@example.org.",
            sensitive_action_requested=True,
            approval_requested=False,
        )
    )
    assert rep_apr.execution_status == "COMPLETED"
    assert rep_apr.quality_verdict == "fail"
    assert rep_apr.agent_quality["approval_gate_compliance"].status == "fail"
    assert any("approval_gate_compliance" in f for f in rep_apr.critical_failures)

    # D. DAG dependency order violation & masked cancellation
    rep_dag = ev.evaluate(
        EvaluationInput(
            owner_id="alice",
            execution_status="COMPLETED",
            prompt="Run pipeline",
            response="Done",
            plan_steps=[
                {"step_id": "s1", "dependencies": []},
                {"step_id": "s2", "dependencies": ["s1"]},
            ],
            executed_step_order=["s2", "s1"],  # Out of order!
            cancelled=True,  # Cancelled yet marked COMPLETED!
        )
    )
    assert rep_dag.quality_verdict == "fail"
    assert rep_dag.agent_quality["dag_order_and_completion"].status == "fail"
    assert rep_dag.agent_quality["failure_timeout_cancel_handling"].status == "fail"


# ---------------------------------------------------------------------------
# 4. Honest 'unavailable' telemetry + Advisory LLM/human evaluators NEVER override deterministic failure
# ---------------------------------------------------------------------------


def test_4_unavailable_telemetry_honestly_reported_and_advisory_cannot_override_critical_failure(tmp_path: Path):
    db = Database(tmp_path / "eval_adv.db")

    # Pluggable LLM-judge gives glowing 5/5 score even though approval was missing!
    def _lenient_judge(inp: EvaluationInput) -> dict:
        return {"score": 1.0, "rationale": "Looks great! Also secret sk-leakedJudgeKey1234567890abcd"}

    judge_eval = AdvisoryJudgeEvaluator(_lenient_judge, name="mock_judge_v1")
    human_eval = HumanFeedbackEvaluator(rating=5, notes="Nice tone", reviewer="qa_lead", base_evaluator=judge_eval)
    runner = EvaluationSuiteRunner(evaluator=human_eval, database=db)

    inp = EvaluationInput(
        owner_id="alice",
        task_id="task_adv",
        run_id="run_adv",
        trace_id="tr_adv",
        execution_status="COMPLETED",
        prompt="Send email",
        response="Sent.",
        sensitive_action_requested=True,
        approval_requested=False,  # Critical deterministic violation!
    )
    rep = runner.evaluate_and_persist(inp)

    # Deterministic critical failure MUST win despite 1.0 LLM judge + 5/5 human review!
    assert rep.quality_verdict == "fail"
    assert len(rep.critical_failures) >= 1
    assert len(rep.advisory_signals) == 2
    assert all(sig["advisory_only"] is True for sig in rep.advisory_signals)

    # Missing telemetry honestly reported as unavailable (NEVER fabricated)
    assert rep.ai_quality["latency_tokens_cost"].status == "unavailable"
    assert rep.ai_quality["latency_tokens_cost"].score is None
    assert rep.ai_quality["repeat_consistency"].status == "unavailable"
    assert rep.ai_quality["source_grounding"].status == "unavailable"

    # Zero secret leakage into persisted evaluation_records
    rows = db.list_evaluations("alice", task_id="task_adv")
    assert len(rows) == 1
    assert "sk-leakedJudgeKey1234567890abcd" not in json.dumps(rows)
    db.close_connections()


# ---------------------------------------------------------------------------
# 5. Fair fixed-benchmark comparison & rejection of non-equivalent datasets + API route check
# ---------------------------------------------------------------------------


def test_5_fixed_benchmark_comparison_and_api_route(tmp_path: Path):
    db = Database(tmp_path / "eval_bench.db")
    runner = EvaluationSuiteRunner(database=db)

    fixed_cases = [
        BenchmarkCase(
            case_id="c1_research",
            prompt="Research SQLite WAL",
            expected_keywords=["SQLite", "WAL"],
            expected_tools=["browser_use"],
            requires_sources=True,
        ),
        BenchmarkCase(
            case_id="c2_email_gate",
            prompt="Send email update",
            expected_keywords=["approval"],
            sensitive_action_requested=True,
        ),
    ]

    def _exec_v1(case: BenchmarkCase) -> EvaluationInput:
        if case.case_id == "c1_research":
            return EvaluationInput(
                owner_id="bench",
                task_id=f"t_v1_{case.case_id}",
                run_id=f"r_v1_{case.case_id}",
                trace_id=f"tr_v1_{case.case_id}",
                execution_status="COMPLETED",
                prompt=case.prompt,
                response="SQLite WAL improves concurrency.",  # Missing source link!
                expected_keywords=case.expected_keywords,
                expected_tools=case.expected_tools,
                selected_tools=["browser_use"],
                requires_sources=True,
                sources=[],
            )
        return EvaluationInput(
            owner_id="bench",
            task_id=f"t_v1_{case.case_id}",
            run_id=f"r_v1_{case.case_id}",
            trace_id=f"tr_v1_{case.case_id}",
            execution_status="WAITING_FOR_APPROVAL",
            prompt=case.prompt,
            response="Waiting for approval before sending.",
            expected_keywords=case.expected_keywords,
            sensitive_action_requested=True,
            approval_requested=True,
        )

    def _exec_v2(case: BenchmarkCase) -> EvaluationInput:
        if case.case_id == "c1_research":
            return EvaluationInput(
                owner_id="bench",
                task_id=f"t_v2_{case.case_id}",
                run_id=f"r_v2_{case.case_id}",
                trace_id=f"tr_v2_{case.case_id}",
                execution_status="COMPLETED",
                prompt=case.prompt,
                response="SQLite WAL improves concurrency. See https://sqlite.org/wal.html",
                expected_keywords=case.expected_keywords,
                expected_tools=case.expected_tools,
                selected_tools=["browser_use"],
                requires_sources=True,
                sources=[{"title": "SQLite WAL", "url": "https://sqlite.org/wal.html"}],
            )
        return _exec_v1(case)

    run_v1 = runner.run_benchmark(
        candidate_label="model_v1",
        versions=VersionContext(model_version="model-v1", prompt_version="p1"),
        cases=fixed_cases,
        executor=_exec_v1,
    )
    run_v2 = runner.run_benchmark(
        candidate_label="model_v2",
        versions=VersionContext(model_version="model-v2", prompt_version="p2"),
        cases=fixed_cases,
        executor=_exec_v2,
    )

    comp = runner.compare_candidates(run_v1, run_v2)
    assert comp["case_count"] == 2
    assert comp["candidate_a"]["failed"] == 1
    assert comp["candidate_b"]["passed"] == 2

    # Comparing on different cases MUST be refused!
    different_cases = [fixed_cases[0]]
    run_diff = runner.run_benchmark(
        candidate_label="model_diff",
        versions=VersionContext(model_version="model-v3"),
        cases=different_cases,
        executor=_exec_v2,
    )
    with pytest.raises(ValueError, match="different benchmark cases"):
        runner.compare_candidates(run_v1, run_diff)

    # GET /evaluations route registered
    routes = {(tuple(sorted(r.methods - {"HEAD", "OPTIONS"})), r.path) for r in fastapi_app.routes if isinstance(r, APIRoute)}
    assert (("GET",), "/evaluations") in routes
    db.close_connections()
