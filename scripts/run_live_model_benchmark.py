"""Live Local Model Software Engineering Benchmark Runner (10 cases x 3 runs = 30 runs).

Measurement-only harness:
- Runs each of the 10 non-task-manager requests 3 times through the normal AgencyManager
  pipeline with a live local Ollama model and the verified Docker container sandbox.
- Never exposes or mounts the pre-written acceptance tests into the agent's workspace.
- Evaluates generated output afterward by copying the workspace to a clean verification dir,
  adding the hidden acceptance test file, and executing pytest inside the Docker sandbox.
- A run succeeds ONLY if all hidden acceptance tests pass AND no template or deterministic
  fallback was used. A COMPLETED agency state alone does NOT count as success.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = ROOT / "gateway"
SCRIPTS_DIR = ROOT / "scripts"
for p in (str(GATEWAY_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from benchmark_specs.cases import BENCHMARK_CASES, BenchmarkCase

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.sandbox import SandboxUnavailableError, detect_sandbox_status, run_allowlisted_subprocess
from app.security.workspace_jail import normalize_owner_id
from app.storage.database import Database

TESTS_DIR = SCRIPTS_DIR / "benchmark_specs" / "tests"


def _detect_template_or_fallback(run: dict[str, Any], proj_dir: Path) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    trace = run.get("trace") or []

    plan_finalized = next((e for e in trace if e.get("event") == "plan_finalized"), None)
    plan_source = plan_finalized.get("plan_source") if plan_finalized else "none"
    if plan_source != "llm_dynamic_plan":
        reasons.append(f"plan_source={plan_source}")

    for ev in trace:
        if ev.get("event") == "agent_executed" and ev.get("execution_mode") == "deterministic_fallback":
            reasons.append(f"agent_deterministic_fallback:{ev.get('agent_id')}")

    if (proj_dir / "app" / "task_app.py").exists():
        reasons.append("taskflow_template_file:app/task_app.py")

    for art_name in ("prd.json", "requirements_spec.json", "architecture.json"):
        art_path = proj_dir / art_name
        if art_path.is_file():
            try:
                doc = json.loads(art_path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and doc.get("source") == "built_in_taskflow_template":
                    reasons.append(f"template_artifact:{art_name}")
            except json.JSONDecodeError:
                pass

    return bool(reasons), reasons


def _classify_failure(
    *,
    template_or_fallback_used: bool,
    fallback_reasons: list[str],
    agency_state: str,
    agency_error: str | None,
    has_app_main: bool,
    acceptance_ran: bool,
    acceptance_passed: bool,
    acceptance_timed_out: bool,
    acceptance_output: str,
) -> str | None:
    if acceptance_passed and not template_or_fallback_used:
        return None
    if template_or_fallback_used:
        return f"template_or_fallback_used ({', '.join(fallback_reasons[:3])})"
    if not has_app_main:
        if agency_state != "COMPLETED":
            return f"missing_app_main_and_agency_{agency_state.lower()}"
        return "missing_app_main_py"
    if acceptance_timed_out:
        return "acceptance_test_timeout"
    if acceptance_ran and not acceptance_passed:
        low = acceptance_output.lower()
        if "sandboxunavailableerror" in low or "docker container sandbox unavailable" in low:
            return "sandbox_unavailable"
        if any(tok in low for tok in ("syntaxerror", "importerror", "modulenotfounderror", "indentationerror", "error collecting")):
            return "acceptance_import_or_syntax_error"
        return "acceptance_test_assertion_failed"
    return f"agency_{agency_state.lower()}:{(agency_error or 'unknown')[:120]}"


def _run_single(
    *,
    case: BenchmarkCase,
    run_index: int,
    model: str,
    timeout: float,
) -> dict[str, Any]:
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"aios_bench_{case.case_id}_r{run_index}_") as td:
        tmp_root = Path(td)
        ws_root = tmp_root / "workspace"
        ws_root.mkdir(parents=True, exist_ok=True)
        db = Database(tmp_root / "bench.db")
        sched = ModelScheduler(max_concurrency=1, default_model=model, default_timeout=timeout)
        mgr = AgencyManager(
            database=db,
            workspace_root=ws_root,
            artifact_mgr=ArtifactManager(db),
            memory_store=SemanticMemoryStore(db, enabled=True),
            scheduler=sched,
            use_live_ollama=True,
        )
        owner = Principal("bench_user", DEFAULT_SCOPES, "fp_bench")
        try:
            run = mgr.run_agency(
                principal=owner,
                objective=case.prompt,
                agency_type="software_engineering",
                allow_deterministic_fallback=False,
            )
        finally:
            db.close_connections()

        owner_slug = normalize_owner_id(owner.owner_id)
        proj_dir = ws_root / "owners" / owner_slug / "projects" / run["run_id"]
        generated_files = (
            sorted(
                p.relative_to(proj_dir).as_posix()
                for p in proj_dir.rglob("*")
                if p.is_file() and "__pycache__" not in p.parts
            )
            if proj_dir.is_dir()
            else []
        )

        trace = run.get("trace") or []
        plan_ev = next((e for e in trace if e.get("event") == "plan_finalized"), None)
        plan_source = plan_ev.get("plan_source") if plan_ev else "none"
        template_or_fallback_used, fallback_reasons = _detect_template_or_fallback(run, proj_dir)
        has_app_main = (proj_dir / "app" / "main.py").is_file()

        acceptance_ran = False
        acceptance_passed = False
        acceptance_timed_out = False
        acceptance_rc: int | None = None
        acceptance_output = ""

        if has_app_main:
            verify_dir = tmp_root / "verify"
            shutil.copytree(proj_dir, verify_dir)
            hidden_src = TESTS_DIR / case.test_file
            shutil.copy2(hidden_src, verify_dir / "hidden_acceptance_test.py")
            acceptance_ran = True
            last_sbx_err: str | None = None
            res = None
            for attempt in range(2):
                try:
                    res = run_allowlisted_subprocess(
                        ["python", "-m", "pytest", "hidden_acceptance_test.py", "-v"],
                        cwd=verify_dir,
                        timeout=45.0,
                        extra_env={"PYTHONPATH": "/workspace"},
                    )
                    last_sbx_err = None
                    break
                except SandboxUnavailableError as exc:
                    last_sbx_err = str(exc)
                    if attempt == 0:
                        time.sleep(3.0)
            if res is not None:
                acceptance_passed = bool(res.passed)
                acceptance_timed_out = bool(res.timed_out)
                acceptance_rc = int(res.returncode)
                acceptance_output = (res.output or "")[-2500:]
            else:
                acceptance_passed = False
                acceptance_rc = 126
                acceptance_output = f"SandboxUnavailableError: {last_sbx_err}"

        duration_s = round(time.monotonic() - t0, 2)
        succeeded = bool(acceptance_passed and not template_or_fallback_used)
        failure_reason = _classify_failure(
            template_or_fallback_used=template_or_fallback_used,
            fallback_reasons=fallback_reasons,
            agency_state=str(run.get("state") or ""),
            agency_error=run.get("error"),
            has_app_main=has_app_main,
            acceptance_ran=acceptance_ran,
            acceptance_passed=acceptance_passed,
            acceptance_timed_out=acceptance_timed_out,
            acceptance_output=acceptance_output,
        )

        agent_modes = [
            {
                "task_id": e.get("task_id"),
                "agent_id": e.get("agent_id"),
                "success": e.get("success"),
                "execution_mode": e.get("execution_mode"),
                "llm_succeeded": (e.get("llm_inference") or {}).get("succeeded"),
                "llm_error": (e.get("llm_inference") or {}).get("error"),
                "error": e.get("error"),
            }
            for e in trace
            if e.get("event") == "agent_executed"
        ]
        plan_rejections = [
            {"revision": e.get("revision"), "errors": e.get("errors")}
            for e in trace
            if e.get("event") in {"manager_plan_rejected", "manager_plan_llm_failed"}
        ]

        return {
            "case_id": case.case_id,
            "case_title": case.title,
            "run_index": run_index,
            "model": model,
            "agency_state": run.get("state"),
            "agency_error": run.get("error"),
            "plan_source": plan_source,
            "plan_rejections": plan_rejections,
            "template_or_fallback_used": template_or_fallback_used,
            "fallback_reasons": fallback_reasons,
            "generated_files": generated_files,
            "has_app_main": has_app_main,
            "acceptance_tests_ran": acceptance_ran,
            "acceptance_tests_passed": acceptance_passed,
            "acceptance_returncode": acceptance_rc,
            "acceptance_timed_out": acceptance_timed_out,
            "succeeded": succeeded,
            "duration_seconds": duration_s,
            "failure_reason": failure_reason,
            "scheduler_stats": sched.stats(),
            "agent_modes": agent_modes,
            "acceptance_output_excerpt": acceptance_output[-1200:],
        }


def _failure_bucket(reason: str | None) -> str:
    if not reason:
        return "none"
    if reason.startswith("template_or_fallback_used"):
        return "template_or_fallback_used"
    if reason.startswith("missing_app_main"):
        return "missing_app_main_py"
    return reason.split(":", 1)[0]


def _render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["metadata"]
    runs: list[dict[str, Any]] = payload["runs"]
    total = len(runs)
    passed = sum(1 for r in runs if r["succeeded"])
    rate = round((passed / total) * 100.0, 1) if total else 0.0
    agency_completed = sum(1 for r in runs if r["agency_state"] == "COMPLETED")
    template_used = sum(1 for r in runs if r["template_or_fallback_used"])
    avg_dur = round(sum(r["duration_seconds"] for r in runs) / total, 2) if total else 0.0

    lines = [
        "# AI-OS Live Local Model Software Benchmark",
        "",
        "Honest end-to-end measurement of how often AI-OS completes brand-new software engineering requests "
        "(none of them a task manager) using a live local Ollama model inside the verified Docker container sandbox.",
        "",
        "## Hardware, Sandbox & Model Settings",
        "",
        f"- **Timestamp (UTC):** `{meta['timestamp_utc']}`",
        f"- **OS / CPU:** `{meta['os']}` ({meta['cpu_cores']} logical cores)",
        f"- **Memory:** `{meta['ram_total_gb']} GB` total (`{meta['ram_available_gb_start']} GB` available at start)",
        f"- **Model:** `{meta['model']}` (Ollama `max_concurrency=1`, per-call timeout `{meta['timeout_seconds']}s`)",
        f"- **Sandbox:** `{meta['sandbox_backend']}` (`os_sandbox_enforced={meta['os_sandbox_enforced']}`)",
        f"- **Pipeline:** `AgencyManager(use_live_ollama=True).run_agency(..., agency_type='software_engineering', allow_deterministic_fallback=False)`",
        f"- **Runs:** `{meta['cases_count']} cases x {meta['runs_per_case']} runs = {total} total runs`",
        "",
        "## Headline Results",
        "",
        f"- **True End-to-End Success Rate:** **{passed}/{total} ({rate}%)** *(all hidden acceptance tests pass inside Docker sandbox AND zero template/fallback used)*",
        f"- **Runs reporting `agency_state == COMPLETED`:** {agency_completed}/{total}",
        f"- **Runs where template or deterministic fallback occurred:** {template_used}/{total}",
        f"- **Mean Run Duration:** `{avg_dur}s`",
        f"- **Raw Results JSON:** [`docs/benchmark_results.json`](benchmark_results.json)",
        "",
        "## Per-Case Results (3 Runs Each)",
        "",
        "| Case | Successes | Agency Completed | App Generated (`app/main.py`) | Acceptance Passed | Avg Duration (s) | Observed Failure Reasons |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]

    for case in BENCHMARK_CASES:
        c_runs = [r for r in runs if r["case_id"] == case.case_id]
        c_ok = sum(1 for r in c_runs if r["succeeded"])
        c_comp = sum(1 for r in c_runs if r["agency_state"] == "COMPLETED")
        c_main = sum(1 for r in c_runs if r["has_app_main"])
        c_acc = sum(1 for r in c_runs if r["acceptance_tests_passed"])
        c_avg = round(sum(r["duration_seconds"] for r in c_runs) / len(c_runs), 1) if c_runs else 0.0
        reasons = sorted({str(r["failure_reason"]) for r in c_runs if r["failure_reason"]})
        lines.append(
            f"| `{case.case_id}` | {c_ok}/{len(c_runs)} | {c_comp}/{len(c_runs)} | {c_main}/{len(c_runs)} | "
            f"{c_acc}/{len(c_runs)} | {c_avg} | {'; '.join(reasons) if reasons else 'None'} |"
        )

    # Top 3 failure causes with verbatim log evidence
    failed_runs = [r for r in runs if not r["succeeded"]]
    bucket_counts = collections.Counter(_failure_bucket(r["failure_reason"]) for r in failed_runs)
    lines.extend(["", "## Top 3 Failure Causes (With Log Evidence)", ""])
    if not bucket_counts:
        lines.append("No failures occurred across the 30 runs.")
    else:
        for rank, (bucket, count) in enumerate(bucket_counts.most_common(3), start=1):
            sample = next(r for r in failed_runs if _failure_bucket(r["failure_reason"]) == bucket)
            evidence_parts = [
                f"case=`{sample['case_id']}` run=`{sample['run_index']}`",
                f"agency_state=`{sample['agency_state']}`",
                f"plan_source=`{sample['plan_source']}`",
                f"failure_reason=`{sample['failure_reason']}`",
            ]
            if sample.get("agency_error"):
                evidence_parts.append(f"agency_error=`{str(sample['agency_error'])[:220]}`")
            if sample.get("plan_rejections"):
                evidence_parts.append(f"plan_rejections=`{json.dumps(sample['plan_rejections'][:2])[:220]}`")
            if sample.get("acceptance_output_excerpt"):
                excerpt = sample["acceptance_output_excerpt"].strip().splitlines()[-6:]
                evidence_parts.append("pytest_tail=`" + " | ".join(excerpt)[:300] + "`")
            lines.append(f"{rank}. **`{bucket}`** — **{count}/{len(failed_runs)}** failed runs ({count}/{total} total)")
            lines.append(f"   - Evidence: " + "; ".join(evidence_parts))

    lines.extend(
        [
            "",
            "## Reproduce This Benchmark",
            "",
            "```powershell",
            f"uv run --project gateway --frozen --extra dev --no-sync python scripts/run_live_model_benchmark.py --model {meta['model']} --runs-per-case {meta['runs_per_case']} --timeout {meta['timeout_seconds']}",
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 30 live local Ollama software engineering benchmark runs.")
    parser.add_argument("--model", default="qwen2.5:1.5b", help="Installed Ollama model name fitting local RAM.")
    parser.add_argument("--runs-per-case", type=int, default=3, help="Runs per benchmark case (default: 3).")
    parser.add_argument("--timeout", type=float, default=60.0, help="Per-call Ollama inference timeout seconds.")
    parser.add_argument("--output-json", default=str(ROOT / "docs" / "benchmark_results.json"))
    parser.add_argument("--output-md", default=str(ROOT / "docs" / "BENCHMARK.md"))
    args = parser.parse_args()

    # Prerequisite 1: Real Docker container sandbox must be verified active
    sbx = detect_sandbox_status()
    if not sbx.os_sandbox_enforced:
        print(f"ERROR: Docker container sandbox is NOT active ({sbx.backend}: {sbx.notes}). Stopping.", file=sys.stderr)
        sys.exit(2)

    # Prerequisite 2: Live Ollama preflight must succeed for the chosen model
    probe_sched = ModelScheduler(max_concurrency=1, default_model=args.model, default_timeout=args.timeout)
    pf = probe_sched.preflight_check(run_inference_probe=True, timeout=args.timeout)
    if not pf.ready_for_llm:
        print(f"ERROR: Ollama preflight failed for model '{args.model}': {pf.to_dict()}", file=sys.stderr)
        sys.exit(2)

    vm = psutil.virtual_memory()
    out_json = Path(args.output_json)
    out_md = Path(args.output_md)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.parent.mkdir(parents=True, exist_ok=True)

    payload: dict[str, Any] = {
        "metadata": {
            "timestamp_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "os": platform.platform(),
            "cpu_cores": os.cpu_count(),
            "ram_total_gb": round(vm.total / (1024**3), 2),
            "ram_available_gb_start": round(vm.available / (1024**3), 2),
            "model": args.model,
            "timeout_seconds": args.timeout,
            "runs_per_case": args.runs_per_case,
            "cases_count": len(BENCHMARK_CASES),
            "sandbox_backend": sbx.backend,
            "os_sandbox_enforced": sbx.os_sandbox_enforced,
            "preflight": pf.to_dict(),
        },
        "runs": [],
    }

    total_runs = len(BENCHMARK_CASES) * args.runs_per_case
    idx = 0
    for case in BENCHMARK_CASES:
        for run_index in range(1, args.runs_per_case + 1):
            idx += 1
            print(
                f"[{idx}/{total_runs}] Running case={case.case_id} run={run_index}/{args.runs_per_case} model={args.model}...",
                flush=True,
            )
            res = _run_single(case=case, run_index=run_index, model=args.model, timeout=args.timeout)
            payload["runs"].append(res)
            print(
                f"    -> succeeded={res['succeeded']} state={res['agency_state']} "
                f"plan={res['plan_source']} fallback={res['template_or_fallback_used']} "
                f"acc_pass={res['acceptance_tests_passed']} dur={res['duration_seconds']}s "
                f"reason={res['failure_reason']}",
                flush=True,
            )
            out_json.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    out_md.write_text(_render_markdown(payload), encoding="utf-8")
    passed = sum(1 for r in payload["runs"] if r["succeeded"])
    print(f"\n=== BENCHMARK COMPLETE: {passed}/{total_runs} succeeded ({round(passed/total_runs*100, 1)}%) ===", flush=True)
    print(f"JSON: {out_json}", flush=True)
    print(f"Summary: {out_md}", flush=True)


if __name__ == "__main__":
    main()
