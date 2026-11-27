# AI-OS Automated Test Results Log

Exact commands executed and actual verified outcomes.

---

## Baseline Run (M0 — 2026-11-23)

1. `python -m unittest discover -s gateway/tests -t gateway -v` -> **BLOCKED BY ENVIRONMENT** (Windows sandbox blocks `socket._fallback_socketpair()` inside `asyncio.ProactorEventLoop`).
2. `python -m unittest discover -s services/openhands/tests -t services/openhands -v` -> **FAILED (2 errors)** (`ModuleNotFoundError: No module named 'openhands'`).

---

## Final Verification Run (M8/M9 — 2026-11-23)

### 1. Python Bytecode Compilation Check
- **Command:** `python -m compileall -q gateway services scripts`
- **Outcome:** **PASSED** (exit code 0, zero syntax/compilation errors across all modules).

### 2. Gateway Unit, Routing, Memory, Execution Security, Agent Services, Orchestration, Roadmap Phases 3–8, API/UI & 12-Scenario Security Regression Suite
- **Command:** `pytest gateway/tests --ignore=gateway/tests/test_self_improvement.py -v`
- **Outcome:** **PASSED — 43 passed in 4.35s** (0 failed, 0 skipped):
  - `test_routing_and_auth.py`: 6/6 passed (51-case EN+AR+adversarial routing dataset at 100% accuracy)
  - `test_memory_isolation.py`: 5/5 passed
  - `test_execution_security.py`: 6/6 passed (real `py_compile`/`unittest` subprocess execution, isolated staging, rollback, concurrency lock)
  - `test_agent_services.py`: 5/5 passed
  - `test_orchestration.py`: 6/6 passed
  - `test_roadmap_phases_3_to_8.py`: 5/5 passed (async jobs, exponential backoff, DLQ, execution records, circuit breakers, Prometheus/JSON metrics, safe fallback, EN+AR BM25+n-gram semantic memory, workspace browser, safe config)
  - `test_security_regressions.py`: 9/9 passed (all 12 mandatory exploit scenarios)
  - `test_api_and_ui.py`: 1/1 passed

### 3. OpenHands Service Unit Tests
- **Command:** `python -m unittest discover -s services/openhands/tests -t services/openhands -v`
- **Outcome:** **PASSED — 3 tests in 0.006s** (`test_max_iterations_is_bounded`, `test_chat_enables_only_file_editor_by_default_and_assisted`, `test_workspace_escape_is_blocked`).

### 4. Architectural Verification Script
- **Command:** `python scripts/verify_system.py`
- **Outcome:** **PASSED** (exit code 0).

### 5. Local Performance & Resource Benchmark
- **Command:** `python scripts/benchmark_local.py`
- **Outcome:** **PASSED**:
  - System RAM: 15.77 GB total / 4.10 GB available
  - Gateway Process RSS: 54.38 MB baseline -> 54.90 MB post-workload (+0.52 MB delta)
  - Intent Classification (510 runs): `p50=0.09 ms`, `p95=0.233 ms`, `mean=0.103 ms`
  - Orchestrator Direct-Chat Fast Path (25 runs, SQLite WAL): `p50=54.26 ms`, `p95=58.52 ms`, `100.0%` success
  - Orchestrator Multi-Step DAG (15 runs, 2 steps + verification, SQLite WAL): `p50=89.461 ms`, `p95=100.055 ms`, `100.0%` success
  - Ollama Live Inference: **BLOCKED BY ENVIRONMENT** (local daemon unreachable in sandbox).

### 6. Async `test_self_improvement.py` & Live Multi-Service E2E
- **Command (for native host / CI):** `pytest gateway/tests/test_self_improvement.py -v`
- **Outcome in Sandbox:** **BLOCKED BY ENVIRONMENT** (`asyncio.ProactorEventLoop` loopback self-pipe restricted in Windows sandbox; configured to execute automatically in `.github/workflows/ci.yml` on Ubuntu CI).
