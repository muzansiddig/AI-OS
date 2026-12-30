"""Live Ollama Benchmark Runner (10 requests x 3 runs = 30 runs) inside Docker Sandbox."""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = ROOT / "gateway"
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from benchmark_cases import BENCHMARK_CASES, BenchmarkSpec  # noqa: E402

from app.agency.manager import AgencyManager  # noqa: E402
from app.artifacts.manager import ArtifactManager  # noqa: E402
from app.config import settings  # noqa: E402
from app.memory.semantic_memory import SemanticMemoryStore  # noqa: E402
from app.orchestration.model_scheduler import ModelScheduler  # noqa: E402
from app.security.auth import DEFAULT_SCOPES, Principal  # noqa: E402
from app.security.sandbox_runner import DockerSandboxRunner, SandboxExecutionSpec  # noqa: E402
from app.storage.database import Database  # noqa: E402

MODEL_NAME = "qwen2.5:1.5b"
RUNS_PER_CASE = 3


def _find_app_dir(project_dir: Path) -> Path:
    for candidate in (project_dir, project_dir / "backend"):
        if (candidate / "app.py").is_file():
            return candidate
    return project_dir


def run_benchmark(
    *,
    model: str = MODEL_NAME,
    runs_per_case: int = RUNS_PER_CASE,
    work_root: Path | None = None,
    use_cloud: bool = False,
    case_ids: list[str] | None = None,
    write_reports: bool = True,
) -> dict[str, Any]:
    if use_cloud:
        load_dotenv(ROOT / ".env", override=True)
        settings.reload()
        model = settings.llm_model
    bench_dir = (work_root or (ROOT / "workspace" / "temp" / ("cloud_benchmark" if use_cloud else "ollama_benchmark"))).resolve()
    bench_dir.mkdir(parents=True, exist_ok=True)
    preflight_sched = (
        ModelScheduler(max_concurrency=1, default_timeout=60.0, use_cloud=True)
        if use_cloud
        else ModelScheduler(max_concurrency=1, default_model=model, default_timeout=45.0)
    )
    preflight = preflight_sched.preflight_check(model=None if use_cloud else model, run_inference_probe=True, timeout=20.0)
    if not preflight.ready_for_llm:
        raise RuntimeError(
            f"LLM preflight failed before benchmark start: {preflight.error} "
            f"(source={preflight.source}, reachable={preflight.ollama_reachable}, installed={preflight.model_installed}, "
            f"healthy={preflight.inference_healthy})."
        )

    sandbox = DockerSandboxRunner()
    principal = Principal("bench_user", DEFAULT_SCOPES, "fp_bench")
    cases = [c for c in BENCHMARK_CASES if not case_ids or c.case_id in case_ids]
    total_planned = len(cases) * runs_per_case

    results: list[dict[str, Any]] = []
    for spec in cases:
        for attempt_idx in range(1, runs_per_case + 1):
            ws = bench_dir / f"{spec.case_id}_run{attempt_idx}"
            ws.mkdir(parents=True, exist_ok=True)
            db = Database(db_path=ws / "bench.db")
            sched = (
                ModelScheduler(max_concurrency=1, default_timeout=60.0, use_cloud=True)
                if use_cloud
                else ModelScheduler(max_concurrency=1, default_model=model, default_timeout=45.0)
            )
            mgr = AgencyManager(
                database=db,
                workspace_root=ws,
                artifact_mgr=ArtifactManager(db),
                memory_store=SemanticMemoryStore(db, enabled=True),
                scheduler=sched,
                use_live_ollama=True,
            )

            t0 = time.monotonic()
            plan_source = "unknown"
            template_or_fallback = True
            tests_passed = False
            failure_reason = ""
            run_state = "UNKNOWN"

            try:
                run = mgr.run_agency(
                    principal=principal,
                    objective=spec.prompt,
                    agency_type="software_engineering",
                    allow_deterministic_fallback=False,
                    options={"task_timeout_seconds": 120.0 if use_cloud else 60.0},
                )
                run_state = str(run.get("state") or "UNKNOWN")
                for ev in run.get("trace", []):
                    if isinstance(ev, dict) and ev.get("event") == "plan_finalized":
                        plan_source = str(ev.get("plan_source") or "unknown")
                template_or_fallback = plan_source != "llm_dynamic_plan"

                if run_state != "COMPLETED":
                    failure_reason = str(run.get("error") or f"run_state={run_state}")[:300]
                elif template_or_fallback:
                    failure_reason = f"template_or_fallback_used:{plan_source}"
                else:
                    proj_dir = ws / "owners" / "bench_user" / "projects" / str(run["run_id"])
                    target_dir = _find_app_dir(proj_dir)
                    test_file = target_dir / "test_hidden_acceptance.py"
                    test_file.write_text(spec.acceptance_test_code, encoding="utf-8")
                    sb_res = sandbox.run(
                        SandboxExecutionSpec(
                            command=["python", "-m", "pytest", "-q", "test_hidden_acceptance.py"],
                            workspace_dir=target_dir,
                            timeout=30.0,
                        )
                    )
                    tests_passed = sb_res.returncode == 0
                    if not tests_passed:
                        failure_reason = (sb_res.stderr or sb_res.stdout or f"pytest_rc={sb_res.returncode}").strip()[:300]
            except Exception as exc:
                failure_reason = f"{type(exc).__name__}: {exc}"[:300]

            dur_s = round(time.monotonic() - t0, 2)
            succeeded = tests_passed and not template_or_fallback and run_state == "COMPLETED"
            results.append(
                {
                    "case_id": spec.case_id,
                    "title": spec.title,
                    "attempt": attempt_idx,
                    "model": model,
                    "run_state": run_state,
                    "plan_source": plan_source,
                    "template_or_fallback_used": template_or_fallback,
                    "acceptance_tests_passed": tests_passed,
                    "succeeded": succeeded,
                    "duration_s": dur_s,
                    "failure_reason": failure_reason,
                }
            )
            print(
                f"[{len(results):02d}/{total_planned:02d}] {spec.case_id}#{attempt_idx}: "
                f"ok={succeeded} state={run_state} plan={plan_source} ({dur_s}s) {failure_reason[:80]}",
                flush=True,
            )

    total = len(results)
    passed = sum(1 for r in results if r["succeeded"])
    fail_reasons = Counter(r["failure_reason"].split(":", 1)[0] for r in results if not r["succeeded"] and r["failure_reason"])

    payload = {
        "model": model,
        "provider": "cloud_openai_compatible" if use_cloud else "ollama",
        "total_runs": total,
        "succeeded_runs": passed,
        "success_rate": round(passed / total, 4) if total else 0.0,
        "top_failure_causes": fail_reasons.most_common(3),
        "runs": results,
    }
    if not write_reports:
        return payload

    json_out = ROOT / "docs" / "benchmark_results.json"
    json_out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    repro_cmd = (
        "gateway\\.venv\\Scripts\\python.exe scripts/run_ollama_benchmark.py --cloud"
        if use_cloud
        else "gateway\\.venv\\Scripts\\python.exe scripts/run_ollama_benchmark.py"
    )
    title = "# Live Cloud LLM Benchmark (`docs/BENCHMARK.md`)" if use_cloud else "# Live Ollama Benchmark (`docs/BENCHMARK.md`)"
    model_note = f"- **Model:** `{model}` (`cloud_openai_compatible`)" if use_cloud else f"- **Model:** `{model}` (selected for ~1.34 GB free RAM / 16 GB total RAM)"
    md_lines = [
        title,
        "",
        model_note,
        "- **Sandbox:** `DockerSandboxRunner` (no network, non-root, read-only rootfs)",
        f"- **Runs:** {passed} / {total} passed (**{round((passed / total) * 100, 1) if total else 0.0}%**)",
        f"- **Reproduce:** `{repro_cmd}`",
        "",
        "## Top Failure Causes",
    ]
    for cause, cnt in fail_reasons.most_common(3):
        md_lines.append(f"- `{cause}`: {cnt} run(s)")
    md_lines.extend(
        [
            "",
            "## Per-Run Summary",
            "| Case | Run | State | Plan Source | Fallback | Tests Passed | Duration (s) | Failure Reason |",
            "|---|---:|---|---|---:|---:|---:|---|",
        ]
    )
    for r in results:
        reason_cell = (r["failure_reason"] or "").replace("\n", " ").replace("|", "/")[:90]
        md_lines.append(
            f"| {r['case_id']} | {r['attempt']} | {r['run_state']} | {r['plan_source']} | "
            f"{r['template_or_fallback_used']} | {r['acceptance_tests_passed']} | {r['duration_s']} | {reason_cell} |"
        )
    (ROOT / "docs" / "BENCHMARK.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return payload


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run AI-OS live software benchmark inside DockerSandboxRunner.")
    parser.add_argument("--cloud", action="store_true", help="Use configured cloud LLM (.env GEMINI_API_KEY / LLM_API_KEY).")
    parser.add_argument("--model", default=MODEL_NAME, help="Local Ollama model name (ignored with --cloud).")
    parser.add_argument("--runs", type=int, default=RUNS_PER_CASE, help="Attempts per case (default: 3).")
    parser.add_argument("--case", action="append", dest="cases", help="Filter to specific case_id (repeatable).")
    parser.add_argument("--no-write", action="store_true", help="Do not overwrite docs/BENCHMARK.md or docs/benchmark_results.json.")
    args = parser.parse_args()
    summary = run_benchmark(
        model=args.model,
        runs_per_case=args.runs,
        use_cloud=args.cloud,
        case_ids=args.cases,
        write_reports=not args.no_write,
    )
    print(json.dumps({k: summary[k] for k in ("model", "provider", "total_runs", "succeeded_runs", "success_rate", "top_failure_causes")}, indent=2))
