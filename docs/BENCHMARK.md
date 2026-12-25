# AI-OS Live Local Model Software Benchmark

Honest end-to-end measurement of how often AI-OS completes brand-new software engineering requests (none of them a task manager) using a live local Ollama model inside the verified Docker container sandbox. No system tuning was performed to pass this benchmark, and no acceptance test was edited after seeing results.

## Hardware, Sandbox & Model Settings

- **Timestamp (UTC):** `2026-12-25T01:44:13Z`
- **OS / CPU:** `Windows-11-10.0.26300-SP0` (8 logical cores)
- **Memory:** `15.77 GB` total (`0.9 GB` available at start with Docker Desktop WSL2 + Ollama loaded)
- **Model:** `qwen2.5:1.5b` (986 MB; chosen to fit available RAM; `max_concurrency=1`, per-call timeout `60.0s`)
- **Sandbox:** `docker:29.8.2 (ai-os-sandbox:latest)` (`os_sandbox_enforced=True`)
- **Pipeline:** `AgencyManager(use_live_ollama=True).run_agency(..., agency_type='software_engineering', allow_deterministic_fallback=False)`
- **Runs:** `10 cases x 3 runs = 30 total runs`

## Headline Results

- **True End-to-End Success Rate:** **0/30 (0.0%)** *(requires all hidden acceptance tests to pass inside the Docker sandbox AND zero template/fallback usage)*
- **Runs reporting `agency_state == COMPLETED`:** `8/30` (`26.7%`) — **none** passed hidden acceptance tests
- **Runs using `plan_source == llm_dynamic_plan`:** `29/30` (`1/30` fell back to deterministic plan)
- **Runs where `app/main.py` was generated:** `13/30` (`0/13` passed hidden acceptance tests)
- **Runs where template or deterministic fallback occurred:** `30/30`
- **Mean Run Duration:** `123.09s` (~61.5 minutes total across 30 runs)
- **Raw Per-Run Data:** [`docs/benchmark_results.json`](benchmark_results.json)

## Per-Case Results (3 Runs Each)

| Case | True Success | Agency `COMPLETED` | `app/main.py` Created | Hidden Acceptance Passed | Avg Duration (s) | Primary Observed Issues |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `unit_converter` | 0/3 | 1/3 | 1/3 | 0/3 | 157.8 | `scheduler_queue_timeout` fallback (3/3); `app/task_app.py` leaked (3/3); acceptance assertion failure on `r2` |
| `library_loans` | 0/3 | 0/3 | 0/3 | 0/3 | 112.1 | `scheduler_queue_timeout` fallback (3/3); `data_analyst_agent` `missing_dataset_path` (3/3); `app/main.py` missing (3/3) |
| `vet_appointments` | 0/3 | 0/3 | 2/3 | 0/3 | 117.1 | `scheduler_queue_timeout` fallback (3/3); `data_analyst_agent` `missing_dataset_path` (3/3); acceptance failures on `r1`, `r3` |
| `expense_tracker` | 0/3 | 2/3 | 3/3 | 0/3 | 86.2 | `scheduler_queue_timeout` fallback (3/3); `app/main.py` generated 3/3 but failed acceptance tests (import/syntax/assertions) |
| `url_shortener` | 0/3 | 2/3 | 1/3 | 0/3 | 213.1 | `scheduler_queue_timeout` fallback (3/3); deterministic plan fallback on `r3`; acceptance failed on `r2` |
| `inventory_stock` | 0/3 | 0/3 | 2/3 | 0/3 | 128.4 | `scheduler_queue_timeout` fallback (3/3); `data_analyst_agent` `missing_dataset_path` (3/3); `app/task_app.py` leaked (3/3) |
| `quiz_grader` | 0/3 | 1/3 | 1/3 | 0/3 | 117.6 | `scheduler_queue_timeout` fallback (3/3); `app/task_app.py` leaked (3/3); acceptance failed on `r1` |
| `parking_lot` | 0/3 | 0/3 | 2/3 | 0/3 | 86.4 | `scheduler_queue_timeout` fallback (3/3); `data_analyst_agent` `missing_dataset_path` (3/3); acceptance failed on `r1`, `r3` |
| `recipe_scaler` | 0/3 | 1/3 | 1/3 | 0/3 | 116.4 | `scheduler_queue_timeout` fallback (3/3); `data_analyst_agent` `missing_dataset_path` (2/3); acceptance failed on `r2` |
| `room_reservations` | 0/3 | 1/3 | 0/3 | 0/3 | 95.8 | `scheduler_queue_timeout` fallback (3/3); `app/task_app.py` leaked (3/3); `app/main.py` missing (3/3) |

## Top 3 Failure Causes (With Verbatim Log Evidence)

1. **Single-slot `ModelScheduler` queue starvation (`scheduler_queue_timeout`) triggering `deterministic_fallback` — `30/30` runs (`134` agent calls; plus `3` `ollama_http_500` errors)**
   - **Mechanism:** `AgencyManager` dispatches independent DAG nodes in parallel (`ThreadPoolExecutor(max_workers=4)`), while `ModelScheduler(max_concurrency=1)` serializes Ollama inference. When a single `qwen2.5:1.5b` call takes 15–25s, queued specialists exceed the wait timeout and fall back to `execution_mode="deterministic_fallback"`.
   - **Log evidence (`room_reservations` run 3):**
     - `agent_id="backend_developer_agent"`, `execution_mode="deterministic_fallback"`, `llm_succeeded=false`, `llm_error="scheduler_queue_timeout"`
     - `agent_id="qa_engineer_agent"`, `execution_mode="deterministic_fallback"`, `llm_succeeded=false`, `llm_error="scheduler_queue_timeout"`
   - **Secondary bug exposed (`24/30` runs leaked `app/task_app.py`):** Each benchmark prompt included the negated phrase `"Do not build a task manager."` Because `template_covers()` uses a positive keyword regex without negation awareness, `"task manager"` matched inside `"Do not build a task manager."`, allowing timed-out `backend_developer_agent` calls to emit TaskFlow (`app/task_app.py`) instead of failing unsupported.

2. **Dynamic LLM planner scheduling `data_analyst_agent` on pure software-engineering requests — `22/30` runs (`50` failed specialist calls)**
   - **Mechanism:** Although `qwen2.5:1.5b` produced schema-valid DAG plans in `29/30` runs, it frequently included `data_analyst_agent` with no CSV `dataset_path`, causing deterministic task failure (`missing_dataset_path`) and `agency_state="PARTIAL_FAILURE"`.
   - **Log evidence (`unit_converter` run 1):**
     - `agency_state="PARTIAL_FAILURE"`, `plan_source="llm_dynamic_plan"`, `agency_error="t4: missing_dataset_path"`
     - `plan_rejections=[{"revision": 0, "errors": ["Model output did not contain a valid JSON plan object."]}]`

3. **Generated `app/main.py` failing hidden acceptance tests (or never being created) — `17/30` runs produced no `app/main.py`, and `13/13` runs that created `app/main.py` failed acceptance tests**
   - **Breakdown across the `13` runs where `app/main.py` existed:** `5` import/syntax errors (`SyntaxError` / `ImportError` / pytest collection failure), `5` HTTP/contract assertion failures, `2` other pytest failures, and `1` transient `SandboxUnavailableError` (Docker probe timeout under low RAM).
   - **Log evidence (`unit_converter` run 2):**
     - `agency_state="COMPLETED"`, `has_app_main=true`, `acceptance_returncode=1`
     - `FAILED hidden_acceptance_test.py::test_health_and_conversions - assert None == ...`
     - `FAILED hidden_acceptance_test.py::test_invalid_unit_conversion_rejected`
   - **Log evidence (`vet_appointments` run 1):**
     - `has_app_main=true`, `acceptance_returncode=1`
     - `FAILED hidden_acceptance_test.py::test_vet_booking_conflict_and_cancellation`

## Notes on Benchmark Integrity

- **Prompt observation (reported, not edited retroactively):** Including `"Do not build a task manager."` in the 10 prompts inadvertently triggered `template_covers()` (a genuine negation-blindness bug in `gateway/app/agency/specialists.py` exposed by the benchmark). Even ignoring the template fallback rule, `0/30` runs passed hidden acceptance tests (`acceptance_tests_passed: 0/30`).
- **No tuning was applied** to `gateway/app/` or any acceptance test file (`scripts/benchmark_specs/tests/*.py`) during or after the 30 runs.

## Reproduce This Benchmark

Prerequisites: Docker Desktop running with `ai-os-sandbox:latest` built (`docker build -f Dockerfile.sandbox -t ai-os-sandbox:latest .`) and Ollama running with `qwen2.5:1.5b` pulled (`ollama pull qwen2.5:1.5b`).

```powershell
uv run --project gateway --frozen --extra dev --no-sync python scripts/run_live_model_benchmark.py --model qwen2.5:1.5b --runs-per-case 3 --timeout 60.0
```
