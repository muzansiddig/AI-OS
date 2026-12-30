# AI-OS — Autonomous Agentic Multi-Agent Agency Platform (Local-First)

**Live Deployment:** https://ai-os-gils.vercel.app/

AI-OS is a local-first, security-hardened multi-agent orchestration and agency platform built on Python, FastAPI, SQLite (WAL mode), and local Ollama inference.

Instead of asking *"Which agent should I use?"*, the user submits an objective — and AI-OS classifies intent safely, validates security policy, builds a dependency-aware DAG plan across specialist agents, executes generated tests and syntax checks strictly inside ephemeral Docker containers (failing closed if Docker is unavailable), runs an independent reviewer-and-correction loop, persists durable state, and delivers verified artifacts.

---

## Scope & Honesty: Template-Based vs. LLM-Generated Behavior

- **Template-based / built-in sample behavior (no live LLM required):**
  - Without a working LLM, `software_engineering` runs only cover the built-in **TaskFlow** task-management starter template (matched via explicit task-management keywords in `template_covers()`). Any other objective (e.g., a veterinary appointment system) ends in `FAILED` with an explicit unsupported reason and zero generated files.
  - Without a user-supplied JSON `evidence_file` containing a `"competitors"` list, `research_agent` outputs a built-in hardcoded competitor list explicitly labeled as sample data (`is_sample_data: true`, `data_source: "built_in_sample_data"`, plus notices in `pricing_comparison.json` and `final_report.md`).
  - Demo review-loop options (`inject_defect_for_review_loop`, `simulate_incomplete_first_draft`) are **off (`False`) by default** and only trigger when explicitly opted in.
  - Data analysis (`data_analyst_agent`), static AST security scanning, API contract verification, SQLite persistence, auth/RBAC, SSRF checks, and job queue recovery execute real deterministic Python/SQLite/Node tools without an LLM.
- **LLM-generated behavior (requires a working LLM):**
  - With a working local Ollama server (or optional cloud chat fallback on `/chat`), `AgencyManager` requests dynamic DAG plans, `product_manager_agent`, `requirements_analyst_agent`, and `software_architect_agent` derive `prd.json`, `requirements_spec.json`, and `architecture.json` from the user's objective and model output (never hardcoded TaskFlow defaults), and coding specialists persist model-generated project files inside the owner's workspace.
  - Automated CI tests verify LLM causal wiring using explicit `test_double` backends (`test_causal_llm_agency_acceptance.py`, `test_p3_p4_evolution.py`, `test_honest_behavior.py`); live Ollama inference requires a local Ollama runtime and is **not** executed in GitHub Actions CI.
- **Docker container sandbox & remaining limits:**
  - All generated/user-supplied code and tests (`sandbox_run_tests`, `workspace_stage_and_test`, `js_syntax_validate`, and `SelfImprovementEngine` test/validation commands) execute through a single `SandboxRunner` interface (`DockerSandboxRunner` + `Dockerfile.sandbox`).
  - Every container runs with `--network none`, non-root user (`1000:1000`), `--read-only` root filesystem, bounded `noexec,nosuid` `/tmp`, `--cap-drop ALL`, `--security-opt no-new-privileges:true`, CPU/memory/swap/PID/time limits, zero host environment variables/secrets, no Docker socket, only the run's workspace mounted at `/workspace`, and unconditional container removal after success, failure, timeout, or cancellation.
  - **Fail-closed:** If Docker or `ai-os-sandbox:latest` is unavailable, code/test execution is refused (`SandboxUnavailableError`) with **no silent fallback to the host**, while non-execution Gateway endpoints (`/health`, `/ready`, chat, sessions, memory, intent routing) continue working.
  - **Remaining limits:** Docker containers share the Linux kernel inside Docker Desktop's WSL2 VM (not a hardware microVM like Firecracker/Kata or user-space kernel like gVisor). The single run's workspace directory is mounted read-write during `pytest` runs (read-only for `js_syntax_validate`), and internal `git` repository inspection in `SelfImprovementEngine` runs on the host repo (strictly limited to `git`, never generated code). Do **not** expose local services to untrusted multi-tenant internet traffic without full deployment security review.

---

## Feature Verification Status

Every subsystem is labeled strictly according to verified execution evidence:

| Subsystem | Status | Evidence / Notes |
| --- | --- | --- |
| Gateway REST API, Auth, Scopes & Rate Limiting | **IMPLEMENTED AND VERIFIED** | All protected routes verified (`test_routing_and_auth.py`, `test_security_regressions.py`) |
| Multilingual Intent Engine (EN + AR + Adversarial) | **IMPLEMENTED AND VERIFIED** | 51/51 labelled evaluation dataset passed (`0%` unsafe fallback) |
| 14-Specialist Multi-Agent Agency Engine (`POST /agency/run`) | **IMPLEMENTED AND VERIFIED** | Parallel DAG execution, inter-agent artifact handoffs, independent reviewer-and-correction loop, cancellation (`POST /agency/runs/{id}/cancel`), mid-run checkpoints, honest failure on uncovered non-LLM objectives, objective-derived LLM PRD/requirements, and sample-data research labeling (`test_agency_e2e_acceptance.py`, `test_causal_llm_agency_acceptance.py`, `test_p3_p4_evolution.py`, `test_honest_behavior.py`) |
| Unified Intelligence Layer (`/capabilities`, `/decisions`) | **IMPLEMENTED AND VERIFIED** | Unified 34-entity CapabilityRegistry, auditable Hybrid DecisionEngine (SQLite `decision_records`), and standalone 3-tier VerificationEngine |
| Real Local Tool Suite (`POST /tools/local/{tool}/execute`) | **IMPLEMENTED AND VERIFIED** | 15 owner-isolated local tools: file I/O, CSV validation/statistics, SVG charts, allowlisted `pytest`/`unittest`/`py_compile`, Python AST security scanner, workspace SQLite, lexical memory, SSRF-checked fetch, JS syntax & API contract validators |
| Centralized Model Scheduler (`GET /model/scheduler`) | **IMPLEMENTED AND VERIFIED** | Single shared bounded-concurrency queue (`max=1` default for 16 GB RAM / 2 GB VRAM) across direct chat & specialists, with tiered local model support (`fast` / `reasoning`) |
| SQLite WAL Persistence (Schema v10, Pooled) & Backups | **IMPLEMENTED AND VERIFIED** | Stored in `runtime_data/ai_os.db` (outside user `workspace/`): `sessions`, `session_messages`, `tasks`, `task_runs`, `execution_spans`, `jobs`, `dead_letter_jobs`, `agent_executions`, `artifacts`, `audit_logs`, `scoped_memory` (FTS5), `agency_runs`, `decision_records`, `evaluation_records`, `desktop_sessions`, `desktop_permissions`, `desktop_action_steps`, `desktop_action_approvals` |
| Unified Trace Architecture & Safe Web Research (Phases 1–2) | **IMPLEMENTED AND VERIFIED** | Unified `task_id`/`run_id`/`trace_id`/`span_id`, W3C `traceparent`, atomic cancel guard, SSRF/redirect/robots.txt/CAPTCHA-safe bounded web research (`test_trace_architecture.py`, `test_phase2_safe_web_research.py`) |
| Safe Coding Workspace, App Workflow Manager & Scoped Access (Phases 3–4) | **IMPLEMENTED AND VERIFIED** | Isolated staging, unified diff artifacts, allowlisted test runner, approval-gated DAG workflows, granular least-privilege scopes, `NetworkAccessPolicy`, and `ProcessTracker` (`test_phase3_safe_coding_workspace.py`, `test_phase4_workflow_app_manager.py`, `test_hardened_scoped_access.py`) |
| AI & Agent Quality Evaluation (`/evaluations`) | **IMPLEMENTED AND VERIFIED** | Pluggable deterministic + advisory + human-feedback evaluators separating AI quality and Agent quality from technical execution status (`test_ai_and_agent_quality_evaluation.py`) |
| Owner-Delegated Desktop Visual Control & Fast E-Stop (`/desktop/*`) | **IMPLEMENTED AND VERIFIED (MOCK/ISOLATED)** | 18 opt-in DB permissions (disabled by default), CAS E-Stop (`<100ms`), separate sensitive action approvals, Dashboard `Desktop Control` tab + permanent `توقف كل التحكم` button; honest `UnconfiguredDesktopBackend` default when no verified OS GUI library is installed (`test_desktop_visual_control.py`) |
| Durable Async Job Queue, Idempotency, Backoff, DLQ & Crash Recovery | **IMPLEMENTED AND VERIFIED** | Duplicate prevention via `idempotency_key` + deterministic `RUNNING` job recovery across simulated Gateway restart (E2E Test 5) |
| Owner-Isolated Memory & Hybrid Lexical Retrieval | **IMPLEMENTED AND VERIFIED** | Lexical BM25 + character 3-gram retrieval (`lexical_bm25_char_ngram` — **not** neural embeddings) over `project`, `preference`, `task`, and `long_term` namespaces |
| Circuit Breakers, Metrics (`/metrics`) & Trace Spans | **IMPLEMENTED AND VERIFIED** | `CLOSED` → `OPEN` → `HALF_OPEN`, safe capability fallback, JSON & Prometheus exposition |
| Operations Dashboard (`/ui`) & Agency Studio | **IMPLEMENTED AND VERIFIED** | Live browser QA on `https://ai-os-gils.vercel.app/` (`1280x800` & `390x844`): `0` console errors, `0` unauthenticated `401` bursts, XSS-safe error banner, live `/ready` Sandbox/LLM status badges, ARIA `tablist`/`tab` accessibility, and `node --check` clean |
| Cloud LLM Fallback (Gemini / OpenAI-Compatible) & Local Ollama | **IMPLEMENTED AND VERIFIED (MOCK/UNIT)** | Local Ollama (`OLLAMA_BASE_URL`) by default; optional cloud chat on Vercel via `GEMINI_API_KEY`, `OPENAI_API_KEY`, or `AI_OS_LLM_API_KEY` (`test_ui_and_cloud_llm_reliability.py`) |
| Docker Container Execution Sandbox (`Dockerfile.sandbox`) | **IMPLEMENTED AND VERIFIED** | Fail-closed `DockerSandboxRunner` (`--network none`, non-root `1000:1000`, `--read-only`, `--cap-drop ALL`, CPU/memory/PID/time limits, workspace-only bind mount, guaranteed `docker rm -f` cleanup); verified against real Docker daemon (`test_docker_sandbox_isolation.py`) |

---

## QA Testing Strategy, Technologies & Verified Results

AI-OS follows an **independent-oracle QA methodology** (not just HTTP `200` or button clicks): actual outputs are checked against independently computed expectations, reloaded from fresh database connections, tested under concurrency and adversarial inputs, and re-verified on every regression run.

### Core Technologies & QA Tooling

| Layer | Technologies & Tools |
| --- | --- |
| **Backend & Orchestration** | Python 3.11 / 3.12, FastAPI, Pydantic v2, SQLite (WAL mode, `BEGIN IMMEDIATE`, FTS5, Schema v10), HTTPX, Uvicorn, `psutil` |
| **Frontend & Dashboard** | HTML5, CSS3 (responsive grid & ARIA landmarks), Vanilla JavaScript, Node.js 22 (`node --check`) |
| **AI & Inference** | Local Ollama (`qwen3:8b` default) + optional Cloud OpenAI-Compatible / Google Gemini API (`gemini-2.5-flash` / `gpt-4o-mini`) |
| **Automated QA & Verification** | `pytest`, Python `unittest`, `compileall`, `ruff` (`E9,F63,F7,F82`), Python `ast` static security scanner, `ThreadPoolExecutor` concurrency/spike harness, Chromium live browser automation QA |
| **CI/CD & Cloud Hosting** | GitHub Actions (`ubuntu-latest` + `windows-latest` × Python `3.11` & `3.12`), Vercel Multi-Service FastAPI deployment (`https://ai-os-gils.vercel.app/`) |

### Test Types & Latest Verified Results

| Test Type | What Is Verified | Test Suite / Evidence | Result |
| --- | --- | --- | --- |
| **Real User E2E (Live & Isolated)** | Live public dashboard load, readiness badges, 8 tabs, empty/invalid/XSS auth handling on `https://ai-os-gils.vercel.app/`; full authenticated lifecycle (sessions, tasks, approvals, workflows, desktop E-Stop) offline | Live Chromium QA *(prior deployment check)* + `test_agency_e2e_acceptance.py`, `test_honest_behavior.py` | **PASS** *(live authenticated cloud chat activates once Vercel env keys are set)* |
| **Functional** | Every tab, button, form, disconnected guard (0 `401` leaks), error banner, honest defaults/failure modes, and workflow state transition | `test_ui_and_cloud_llm_reliability.py`, `test_phase4_workflow_app_manager.py`, `test_honest_behavior.py` | **PASS** |
| **Business Logic & Math Oracles** | CSV statistics (`mean`, `median`, `stdev`, `sum`, duplicates, missing values, Pearson `r=1.0`) checked against independent Python `statistics` oracle; SVG XSS escaping; EN/AR/boundary intent dataset | `test_qa_independent_verification.py`, `test_batch3_intent_and_models.py` | **PASS** |
| **Data Integrity & Deduplication** | Fresh `Database` reconnect persistence (simulating restart/reload), 12-thread concurrent idempotent job enqueue (strictly 1 DB row), concurrent approval race (strictly 1 winner), backup/restore round-trip | `test_qa_independent_verification.py`, `test_batch1_reliability_and_approvals.py` | **PASS** |
| **API & Integration** | All FastAPI endpoints (`/health`, `/ready`, `/chat`, `/tasks`, `/jobs`, `/workflows/*`, `/evaluations`, `/desktop/*`), W3C `traceparent`, service registry/dispatcher/circuit breakers, offline connector mocks | `test_routing_and_auth.py`, `test_trace_architecture.py`, `test_phase2_safe_web_research.py` | **PASS** |
| **AI Quality & Reproducibility** | Separation of technical `execution_status` from AI & Agent quality, fabricated citation/hallucination rejection, deterministic reproducibility across repeated runs, fixed-benchmark fair comparison | `test_ai_and_agent_quality_evaluation.py`, `test_qa_independent_verification.py` | **PASS** |
| **Database & Schema Migrations** | Versioned migrations `v1 -> v10` on isolated temp DB copies, foreign-key `ON DELETE CASCADE`, `BEGIN IMMEDIATE` write safety, strict cross-owner isolation (`OwnershipError`) | `test_desktop_visual_control.py`, `test_batch4_memory_and_fts5.py`, `test_memory_isolation.py` | **PASS** |
| **Security & Static AST Audit** | SQL injection in FTS5/memory, XSS payloads, SSRF (`127.0.0.1`, `[::1]`, `::ffff:127.0.0.1`, `169.254.169.254`, hex/decimal/octal IPs, redirects), workspace jail, allowlisted commands, real Docker container escape/resource/fail-closed isolation, 18 opt-in desktop permissions, zero `eval`/`exec`/`shell=True` in `gateway/app` | `test_docker_sandbox_isolation.py`, `test_hardened_scoped_access.py`, `test_security_regressions.py`, `test_execution_security.py`, `test_qa_independent_verification.py` | **PASS** |
| **Performance (Load / Stress / Spike)** | 200-op parallel `Auth + IntentEngine` burst (`p95 < 25ms`, `p99 < 60ms`), 40 concurrent SQLite WAL read/write ops (0 lock failures), Desktop E-Stop latency across 10 sessions (`max < 100ms`) | `test_qa_independent_verification.py`, `test_desktop_visual_control.py` | **PASS** *(external k6/Locust/Lighthouse cloud load tests not run locally)* |
| **UI/UX & Accessibility (A11y)** | Zero console errors, zero `alert()` popups, ARIA `tablist`/`tab`/`aria-selected`/`aria-label`, symmetric `4x2` tab grid, privacy shield on desktop screenshots, permanent `توقف كل التحكم` E-Stop button | Live Chromium QA + `test_ui_and_cloud_llm_reliability.py` | **PASS** |
| **Responsive & Compatibility** | Desktop (`1280x800`) and Mobile (`390x844`) layout verified in Chromium with zero horizontal overflow and natural mobile scrolling | Live Chromium QA | **PASS (Chromium)** *(Firefox/Edge require multi-browser Playwright CI)* |
| **Full Regression Suite** | End-to-end re-execution across Gateway (with real Docker sandbox), TaskFlow reference project, OpenHands, JS syntax, Python bytecode, and architectural checks | Local Windows + Docker Desktop WSL2 & GitHub Actions CI (`ubuntu` & `windows`, Python `3.11` & `3.12`) | **225/225 Gateway (+ 4 subtests) + 3/3 OpenHands + 4/4 `verify_system.py` PASSED (`0` errors)** |

---

## Specialist Agents (`GET /agency/agents`)

AI-OS provides 14 distinct specialist agents with independent execution contexts, explicit tool allowlists, and shared bounded model scheduling:

1. `research_agent` — Market & competitor evidence loading (uses user-supplied JSON `evidence_file` when provided; otherwise outputs clearly labeled hardcoded sample data)
2. `technical_research_agent` — Technical feasibility & hardware constraints
3. `product_manager_agent` — Objective-derived PRD & acceptance criteria on the LLM path (TaskFlow starter template only when running deterministic TaskFlow mode)
4. `requirements_analyst_agent` — Objective-derived testable specs & edge cases on the LLM path (TaskFlow template only in deterministic TaskFlow mode)
5. `business_analyst_agent` — Pricing comparison & business modeling (propagates sample-data labeling from upstream research)
6. `software_architect_agent` — Objective-derived modular architecture, SQLite schema, & API contracts on the LLM path (TaskFlow defaults only in TaskFlow template mode)
7. `backend_developer_agent` — LLM-generated custom backend code (or TaskFlow starter template only for TaskFlow objectives)
8. `frontend_developer_agent` — LLM-generated HTML/JS UI (or TaskFlow starter UI only for TaskFlow objectives)
9. `integration_engineer_agent` — Frontend/backend API contract & JS syntax verification
10. `ai_engineer_agent` — Local LLM & inference budget specification
11. `data_analyst_agent` — CSV validation, reproducible statistics, correlations, & SVG visualizations
12. `qa_engineer_agent` — Automated `pytest` authoring & isolated Docker container test execution (fail-closed)
13. `security_reviewer_agent` — Independent Python AST static security scanning & deliverable review
14. `technical_writer_agent` — Consolidated Markdown deliverable report authoring

---

## Installation, Startup & Shutdown (Reproducible `uv` Lockfiles)

Each component (`gateway/` and each service under `services/`) maintains its own independent `pyproject.toml` and `uv.lock`. Heavy optional SDKs (`browser-use`, `crewai`, `open-interpreter`, `openhands-sdk`) are **not** installed unless explicitly requested via `--extra`.

Prerequisites: Python 3.11+ (`3.12+` required for `services/openhands`), [`uv`](https://docs.astral.sh/uv/), Node.js 22+, Ollama (`ollama pull qwen3:8b`).

```powershell
# 1. Install Gateway + dev/test tools from gateway/uv.lock (one command on a clean machine)
uv sync --project gateway --frozen --extra dev

# 2. Configure secrets
copy .env.example .env
# Edit .env and set strong random values for AI_OS_API_KEY and AI_OS_INTERNAL_TOKEN

# 3. Start Ollama
ollama serve

# 4. Start AI-OS Gateway from the locked environment
uv run --project gateway --frozen --no-sync uvicorn app.main:app --app-dir gateway --host 127.0.0.1 --port 8000
# Or on Windows with helper scripts (activate gateway\.venv\Scripts\Activate.ps1 first):
# .\scripts\start_aios.cmd

# 5. Open the Operations Dashboard
# http://127.0.0.1:8000/ui

# 6. Clean shutdown (when using start_aios.cmd)
.\scripts\stop_aios.cmd
```

### Optional Service Environments & Heavy SDK Extras

```powershell
# Core service dependencies only (no heavy SDKs installed):
uv sync --project services/autogpt --frozen
uv sync --project services/browser-use --frozen
uv sync --project services/crewai --frozen
uv sync --project services/open-interpreter --frozen
uv sync --project services/openhands --frozen          # requires Python 3.12+

# Opt in to an optional heavy SDK explicitly when needed:
# uv sync --project services/browser-use --frozen --extra browser
# uv sync --project services/crewai --frozen --extra crewai
# uv sync --project services/open-interpreter --frozen --extra interpreter
# uv sync --project services/openhands --frozen --extra openhands
```

### Docker Container Sandbox Setup on Windows (Docker Desktop + WSL2)

Generated code and test execution require Docker with Linux containers. Without Docker, execution fails closed with a clear error while the rest of AI-OS stays operational.

1. Enable **WSL2** (`wsl --install` in an elevated PowerShell, then reboot if prompted).
2. Install and start **Docker Desktop for Windows** with the **WSL 2 based engine** enabled (`Settings -> General -> Use the WSL 2 based engine`).
3. Verify the Docker daemon is reachable and build the hardened sandbox image once:

```powershell
docker info --format "{{.ServerVersion}}"
docker build -f Dockerfile.sandbox -t ai-os-sandbox:latest .
```

Optional environment variable: set `AI_OS_SANDBOX_IMAGE` if you tag the sandbox image differently (defaults to `ai-os-sandbox:latest`).

### Docker (Locked Gateway Runtime Build)

```powershell
docker build -t ai-os-gateway .
docker run --rm -p 8000:8000 ai-os-gateway
# Verify: http://127.0.0.1:8000/health -> HTTP 200
```

## Exact Verification & Test Commands

```powershell
uv sync --project gateway --frozen --extra dev
uv run --project gateway --frozen --extra dev --no-sync python -m ruff check --select E9,F63,F7,F82 gateway services scripts examples
uv run --project gateway --frozen --extra dev --no-sync python -m compileall -q -x "[/\\]\.venv[/\\]" gateway services scripts examples
uv run --project gateway --frozen --extra dev --no-sync python -m pip_audit --progress-spinner off
node --check gateway/app/static/app.js
node --check examples/taskflow_reference/frontend/app.js
uv run --project gateway --frozen --extra dev --no-sync pytest gateway/tests -v
uv run --project gateway --frozen --extra dev --no-sync pytest examples/taskflow_reference/tests/test_task_app.py -v
uv sync --project services/openhands --frozen
uv run --project services/openhands --frozen --no-sync python -m unittest discover -s services/openhands/tests -t services/openhands -v
uv run --project gateway --frozen --extra dev --no-sync python scripts/verify_system.py
uv run --project gateway --frozen --extra dev --no-sync python scripts/benchmark_local.py
```

## Computer Use Engine (Optional `--extra computer-use`)

AI-OS includes a modular, locally powered Computer Use Engine (`gateway/app/computer_use/`) built on top of the existing `DesktopAutomationController`, `PolicyEngine`, `DecisionEngine`, and SQLite persistence:

- **Perception Engine:** Multi-monitor DPI-aware `mss` capture, `RapidOCR` ONNX text localization with LRU frame caching, OpenCV state diffing / modal popup / challenge detection, and tiered semantic → OCR → optional local VLM grounding.
- **Interaction Adapters:** Native Windows Win32 `SendInput` + clipboard, Win32 window manager, COM-isolated Windows UI Automation (`pywinauto`), least-privilege Windows OS adapter, unified `Playwright` + Chromium CDP browser adapter (Chrome / Edge / Firefox), `.xlsx` spreadsheet builder (`openpyxl`), and `.eml` local draft creator.
- **Strategy, Safety & Recovery:** Dynamic `InteractionStrategyEngine` (UIA → DOM/CDP → App/OS API → OCR → VLM → Coords with mid-task switching), 4-tier `ActionSafetyClassifier`, `ClosedLoopComputerUseRunner`, `RecoveryAgent`, and SQLite `CheckpointStore`.

```powershell
# Install optional Computer Use dependencies from gateway/uv.lock
uv sync --project gateway --frozen --extra dev --extra computer-use

# Run Computer Use unit & integration tests
uv run --project gateway --frozen --extra dev --extra computer-use --no-sync pytest gateway/tests/test_computer_use_*.py -v

# Run 15-category benchmark & Real-World Acceptance Tests A–E
uv run --project gateway --frozen --extra dev --extra computer-use --no-sync python scripts/run_computer_use_benchmark.py
uv run --project gateway --frozen --extra dev --extra computer-use --no-sync python scripts/computer_use_acceptance_tests.py
```

### Computer Use Documentation
- [Computer Use Architecture, Audit & File Manifest](docs/COMPUTER_USE_ARCHITECTURE.md)
- [Benchmark & Hardware Compatibility Report](docs/COMPUTER_USE_BENCHMARK.md) ([raw JSON](docs/computer_use_benchmark_results.json))
- [Final Real-World Acceptance Report (Tests A–E)](docs/COMPUTER_USE_ACCEPTANCE_REPORT.md) ([raw JSON](docs/computer_use_acceptance_results.json))
- [Installation, Configuration, Troubleshooting & Developer Guide](docs/COMPUTER_USE_GUIDE.md)
- [Live Local Model Software Benchmark](docs/BENCHMARK.md) — `0/30` passed with `qwen2.5:1.5b` (16 GB RAM / ~1.34 GB free RAM; honest failure analysis recorded)

---

## Author & License

**Author:** Muzan Ali— https://github.com/muzansiddig/AI-OS  
**License:** [MIT License](LICENSE)  
**Disclaimer:** Do not enable unrestricted host execution or expose local services to the public internet without verified OS container isolation and deployment security review.
