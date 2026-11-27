"""Phase E, G, and I End-to-End Acceptance Tests (Tests 1–5 + Real Tool Security & Trace Verification)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.memory.session import OwnershipError
from app.orchestration.job_queue import JobQueueManager, JobState
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.storage.database import Database


def _make_agency(tmp_path: Path) -> tuple[AgencyManager, Database, Principal, Principal]:
    db = Database(tmp_path / "agency.db")
    art = ArtifactManager(database=db)
    mem = SemanticMemoryStore(database=db, enabled=True)
    sched = ModelScheduler(max_concurrency=1)
    mgr = AgencyManager(
        database=db,
        workspace_root=tmp_path,
        artifact_mgr=art,
        memory_store=mem,
        scheduler=sched,
        use_live_ollama=False,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp_alice")
    bob = Principal("bob", DEFAULT_SCOPES, "fp_bob")
    return mgr, db, alice, bob


def test_e2e_1_research_agency_with_parallelism_and_review_revision_loop(tmp_path: Path):
    """Phase I Test 1: Research Agency — parallel tasks, reviewer rejection -> revision -> approval -> report."""
    mgr, db, alice, bob = _make_agency(tmp_path)
    objective = (
        "Research the market for an AI-powered productivity SaaS, identify competitors, "
        "compare their pricing and features, and deliver a structured market research report."
    )

    run = mgr.run_agency(
        principal=alice,
        objective=objective,
        agency_type="research",
        options={"simulate_incomplete_first_draft": True},
    )

    assert run["state"] == "COMPLETED", f"Unexpected failure: {run['error']}"
    trace = run["trace"]

    # Verify parallel execution occurred for independent research tasks
    assert any(ev.get("event") == "parallel_batch_started" for ev in trace)

    # Verify independent reviewer REJECTED rev 0 and APPROVED rev 1 after revision!
    reviews = [ev for ev in trace if ev.get("event") == "reviewer_evaluated" and ev.get("target_task_id") == "t_market"]
    assert len(reviews) == 2
    assert reviews[0]["approved"] is False and len(reviews[0]["defects"]) >= 1
    assert reviews[1]["approved"] is True

    # Verify real persisted artifacts on disk & owner isolation (partitioned under owners/<owner_id>/projects/)
    report_file = tmp_path / "owners" / "alice" / "projects" / run["run_id"] / "final_report.md"
    assert report_file.is_file()
    report_text = report_file.read_text(encoding="utf-8")
    assert "Market & Competitor Findings" in report_text
    assert "Pricing & Business Analysis" in report_text

    # Cross-owner isolation: Bob cannot read Alice's agency run
    with pytest.raises(OwnershipError):
        mgr.get_run(bob.owner_id, run["run_id"])


def test_e2e_2_software_engineering_agency_builds_tests_repairs_and_verifies_real_app(tmp_path: Path):
    """Phase I Test 2: Software Engineering Agency — builds real working Task App, real pytest catches bug, repairs, passes."""
    mgr, _db, alice, _bob = _make_agency(tmp_path)
    objective = (
        "Build a small working task-management application with authentication, "
        "CRUD operations, a database, and automated tests."
    )

    run = mgr.run_agency(
        principal=alice,
        objective=objective,
        agency_type="software_engineering",
        options={"inject_defect_for_review_loop": True},
    )

    assert run["state"] == "COMPLETED", f"Software engineering agency failed: {run['error']}"
    trace = run["trace"]

    # Verify distinct specialist roles executed
    agents_executed = {ev.get("agent_id") for ev in trace if ev.get("event") in {"agent_executed", "reviewer_evaluated"}}
    assert {
        "product_manager_agent",
        "software_architect_agent",
        "backend_developer_agent",
        "frontend_developer_agent",
        "qa_engineer_agent",
        "security_reviewer_agent",
        "technical_writer_agent",
    }.issubset(agents_executed)

    # Verify QA Engineer ran REAL pytest, REJECTED rev 0 due to cross-owner delete defect,
    # Backend Developer REVISED in rev 1, and QA Engineer APPROVED rev 1!
    qa_reviews = [ev for ev in trace if ev.get("event") == "reviewer_evaluated" and ev.get("agent_id") == "qa_engineer_agent"]
    assert len(qa_reviews) == 2
    assert qa_reviews[0]["approved"] is False
    assert any("delete_task" in d for d in qa_reviews[0]["defects"])
    assert qa_reviews[1]["approved"] is True

    # Verify Security Reviewer AST scan approved generated codebase with 0 findings
    sec_events = [ev for ev in trace if ev.get("agent_id") == "security_reviewer_agent"]
    assert sec_events and sec_events[-1]["approved"] is True

    # Verify all deliverable files exist on disk (owner-partitioned)
    proj_dir = tmp_path / "owners" / "alice" / "projects" / run["run_id"]
    assert (proj_dir / "prd.json").is_file()
    assert (proj_dir / "architecture.json").is_file()
    assert (proj_dir / "app" / "task_app.py").is_file()
    assert (proj_dir / "frontend" / "index.html").is_file()
    assert (proj_dir / "tests" / "test_task_app.py").is_file()
    assert (proj_dir / "final_report.md").is_file()


def test_e2e_3_data_analysis_agency_validates_computes_charts_and_reviews(tmp_path: Path):
    """Phase I Test 3: Data Analysis Agency — real CSV validation, reproducible stats, real SVG charts, independent review."""
    mgr, _db, alice, _bob = _make_agency(tmp_path)
    dataset_dir = tmp_path / "uploads"
    dataset_dir.mkdir(parents=True, exist_ok=True)
    csv_file = dataset_dir / "saas_metrics.csv"
    csv_file.write_text(
        "region,users,revenue,churn_pct\n"
        "NA,120,2400,2.1\n"
        "EU,95,1900,1.8\n"
        "APAC,80,1500,2.5\n"
        "NA,150,3100,1.9\n"
        "EU,110,2250,\n"
        "APAC,80,1500,2.5\n",
        encoding="utf-8",
    )

    run = mgr.run_agency(
        principal=alice,
        objective="Analyze the supplied SaaS dataset, identify meaningful patterns, produce visualizations, and write an evidence-based report.",
        agency_type="data_analysis",
        options={
            "dataset_path": "uploads/saas_metrics.csv",
            "group_by": "region",
            "value_column": "revenue",
        },
    )

    assert run["state"] == "COMPLETED", f"Data analysis agency failed: {run['error']}"
    proj_dir = tmp_path / "owners" / "alice" / "projects" / run["run_id"]
    summary = json.loads((proj_dir / "analysis_summary.json").read_text(encoding="utf-8"))
    assert summary["dataset_stats"]["row_count"] == 6
    assert summary["dataset_stats"]["validation"]["total_missing"] == 1
    assert summary["dataset_stats"]["validation"]["duplicate_rows"] == 1
    assert summary["dataset_stats"]["grouped_summary"]["NA"]["sum"] == 5500.0
    assert len(summary["charts"]) == 2
    for chart_rel in summary["charts"]:
        svg_path = tmp_path / chart_rel
        assert svg_path.is_file() and "<svg" in svg_path.read_text(encoding="utf-8")
    assert (proj_dir / "final_report.md").is_file()


def test_e2e_4_failure_recovery_reassignment_and_honest_partial_failure(tmp_path: Path):
    """Phase I Test 4: Controlled agent failure -> retry/reassignment OR honest PARTIAL_FAILURE (never false success)."""
    mgr, _db, alice, _bob = _make_agency(tmp_path)

    # Case A: Controlled failure of business_analyst_agent (no fallback) -> preserves research & tech outputs, reports PARTIAL_FAILURE
    def inject_ba_failure(agent_id: str, attempt: int) -> str | None:
        if agent_id == "business_analyst_agent":
            return "Simulated upstream pricing calculator crash"
        return None

    run_partial = mgr.run_agency(
        principal=alice,
        objective="Research productivity SaaS market",
        agency_type="research",
        options={"simulate_incomplete_first_draft": False},
        fault_injector=inject_ba_failure,
    )
    assert run_partial["state"] == "PARTIAL_FAILURE"
    assert run_partial["error"] is not None
    assert any(ev.get("event") == "agent_failure" and ev.get("agent_id") == "business_analyst_agent" for ev in run_partial["trace"])
    # Earlier agents retained their valid persisted artifacts!
    proj_dir = tmp_path / "owners" / "alice" / "projects" / run_partial["run_id"]
    assert (proj_dir / "market_research.json").is_file()
    assert (proj_dir / "technical_research.json").is_file()

    # Case B: Controlled failure of research_agent -> Manager reassigns to fallback technical_research_agent
    def inject_research_failure(agent_id: str, attempt: int) -> str | None:
        if agent_id == "research_agent":
            return "Simulated transient research agent crash"
        return None

    run_reassigned = mgr.run_agency(
        principal=alice,
        objective="Research local AI platform competitors",
        agency_type="research",
        fault_injector=inject_research_failure,
    )
    assert any(
        ev.get("event") == "task_reassigned"
        and ev.get("from_agent") == "research_agent"
        and ev.get("to_agent") == "technical_research_agent"
        for ev in run_reassigned["trace"]
    )


def test_e2e_5_persistent_execution_idempotency_and_gateway_restart_recovery(tmp_path: Path):
    """Phase I Test 5: Long-running job survives simulated Gateway restart without silent loss or duplicate execution."""
    db_file = tmp_path / "persistent_jobs.db"
    db1 = Database(db_file)
    q1 = JobQueueManager(database=db1, base_backoff_seconds=0.1)

    # Enqueue with idempotency key; duplicate submission returns same job_id
    j1 = q1.enqueue(owner_id="alice", prompt="Long analysis task", max_attempts=3, idempotency_key="idem-report-42")
    j1_dup = q1.enqueue(owner_id="alice", prompt="Long analysis task", max_attempts=3, idempotency_key="idem-report-42")
    assert j1_dup["job_id"] == j1["job_id"]
    assert j1_dup["deduplicated"] is True

    # Worker claims job -> now in RUNNING state (attempts=1)
    claimed = q1.claim_next_due_job()
    assert claimed is not None and claimed["state"] == JobState.RUNNING.value and claimed["attempts"] == 1

    # SIMULATE GATEWAY CRASH & RESTART: fresh Database + fresh JobQueueManager on the same SQLite WAL file!
    del q1, db1
    db2 = Database(db_file)
    q2 = JobQueueManager(database=db2, base_backoff_seconds=0.1)
    recovery = q2.recover_interrupted_jobs()
    assert j1["job_id"] in recovery["requeued"]

    recovered_job = q2.get_job("alice", j1["job_id"])
    assert recovered_job is not None and recovered_job["state"] == JobState.RETRY_SCHEDULED.value

    # Fresh worker processes recovered job to COMPLETED
    final_job = q2.process_one(lambda job: {"state": "COMPLETED", "task_id": "t_recovered", "response": "Recovered OK"})
    assert final_job is not None and final_job["state"] == JobState.COMPLETED.value
    assert final_job["attempts"] == 2
    assert final_job["result"]["response"] == "Recovered OK"

    # Audit log recorded the restart recovery
    audits = db2.list_audit_logs(owner_id="alice")
    assert any(a["event_type"] == "job_recovered_after_restart" for a in audits)


def test_real_tool_executor_enforces_permissions_jail_ssrf_and_static_scan(tmp_path: Path):
    """Phase E & G: Verify real tool executor enforces agent allowlists, workspace jail, SSRF, and detects real code flaws."""
    mgr, db, alice, _bob = _make_agency(tmp_path)
    te = mgr.tool_executor

    # 1. Agent allowlist enforcement
    denied = te.execute(
        tool_name="workspace_write_file",
        arguments={"path": "x.txt", "content": "hi"},
        principal=alice,
        allowed_tools={"workspace_read_file"},
        agent_id="readonly_agent",
    )
    assert denied.success is False and "not permitted" in (denied.error or "")

    # 2. Workspace escape & protected .env blocked
    esc = te.execute(tool_name="workspace_read_file", arguments={"path": "../../etc/passwd"}, principal=alice)
    assert esc.success is False and "Security policy" in (esc.error or "")
    env_write = te.execute(tool_name="workspace_write_file", arguments={"path": ".env", "content": "X=1"}, principal=alice)
    assert env_write.success is False

    # 3. SSRF blocked in web_fetch_safe
    ssrf = te.execute(tool_name="web_fetch_safe", arguments={"url": "http://169.254.169.254/latest/meta-data/"}, principal=alice)
    assert ssrf.success is False and "Security policy" in (ssrf.error or "")

    # 4. Command injection (python -c) blocked in sandbox_run_tests
    cmd_inj = te.execute(
        tool_name="sandbox_run_tests",
        arguments={"cwd": ".", "command": ["python", "-c", "import os; print(os.environ)"]},
        principal=alice,
    )
    assert cmd_inj.success is False

    # 5. Real AST static security scanner catches eval(), shell=True, and hardcoded secrets!
    te.execute(
        tool_name="workspace_write_file",
        arguments={
            "path": "bad_code/vuln.py",
            "content": 'import subprocess\nAPI_KEY = "super_secret_token_12345"\neval("1+1")\nsubprocess.run("dir", shell=True)\n',
        },
        principal=alice,
    )
    scan = te.execute(tool_name="security_static_scan", arguments={"path": "bad_code"}, principal=alice)
    assert scan.success is True
    assert scan.output["passed"] is False
    rules = {f["rule"] for f in scan.output["findings"]}
    assert {"hardcoded_secret", "dangerous_eval", "subprocess_shell_true"}.issubset(rules)

    # 6. Real SQLite workspace query works and blocks writes in read_only mode
    w_sql = te.execute(
        tool_name="sqlite_workspace_query",
        arguments={"db_path": "demo/app.db", "sql": "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)", "read_only": False},
        principal=alice,
    )
    assert w_sql.success is True
    ro_block = te.execute(
        tool_name="sqlite_workspace_query",
        arguments={"db_path": "demo/app.db", "sql": "DROP TABLE items", "read_only": True},
        principal=alice,
    )
    assert ro_block.success is False


def test_agency_honestly_distinguishes_llm_inference_from_deterministic_logic(tmp_path: Path):
    """Critical requirement: never label deterministic Python workflow logic as live LLM reasoning."""
    db = Database(tmp_path / "honesty.db")
    sched = ModelScheduler(max_concurrency=1, ollama_base_url="http://127.0.0.1:19999", default_timeout=0.5)
    mgr = AgencyManager(
        database=db,
        workspace_root=tmp_path,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp")
    run = mgr.run_agency(
        principal=alice,
        objective="Research local AI productivity SaaS competitors",
        agency_type="research",
        options={"simulate_incomplete_first_draft": False},
    )
    assert run["state"] == "COMPLETED"
    assert sched.stats()["total_calls"] >= 3
    assert sched.stats()["ollama_successes"] == 0
    agent_events = [ev for ev in run["trace"] if ev.get("event") == "agent_executed"]
    assert len(agent_events) >= 3
    for ev in agent_events:
        assert ev["execution_mode"] == "deterministic_fallback"
        assert ev["llm_inference"]["attempted"] is True
        assert ev["llm_inference"]["succeeded"] is False
