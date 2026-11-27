# AI-OS — Phase Zero Engineering Audit

- **Repository:** `https://github.com/muzansiddig/AI-OS`
- **Audited Commit:** `9f05ba9` (`main...origin/main`, clean working tree prior to this document)
- **Audit Scope:** Strict Phase Zero read-only discovery & baseline verification (no application code modified)
- **Audit Date:** 2026-11-27
- **Target Hardware Baseline (per `.env.example` & `gateway/app/config.py`):** Local-first Windows/Linux workstation (16 GB RAM / 2 GB VRAM, local Ollama `qwen3:8b`)

---

## 1. Facts vs. Assumptions & Verification Boundaries

| Category | Statement | Status |
|---|---|---|
| **Verified Fact** | `git status -sb` clean on `main` at commit `9f05ba9`; Python `3.12.10` active locally. | VERIFIED |
| **Verified Fact** | `python -m compileall -q gateway services scripts` exited `0`; `node --check gateway/app/static/app.js` exited `0`. | VERIFIED |
| **Verified Fact** | `pytest gateway/tests --ignore=gateway/tests/test_self_improvement.py -q` passed **72/72** tests in `12.00s`. | VERIFIED |
| **Verified Fact** | `pytest workspace/projects/run_eceff93a97d1/tests/test_task_app.py -q` passed **8/8** tests in `2.00s`. | VERIFIED |
| **Verified Fact** | `python -m unittest discover -s services/openhands/tests -t services/openhands -v` passed **3/3** tests in `0.007s`. | VERIFIED |
| **Verified Fact** | `python scripts/verify_system.py` passed all 4 architectural checks (exit `0`). | VERIFIED |
| **Verified Fact** | `gateway/app/main.py` imports cleanly, `app.build_middleware_stack()` succeeds, and registers **53 application HTTP endpoints** (+ 4 OpenAPI/docs routes = 57 routes). | VERIFIED |
| **Verified Fact** | `ruff` and `mypy` are **not installed** in the local environment (`exit 1`) and are **not configured** in `gateway/pyproject.toml` or `.github/workflows/ci.yml`. | VERIFIED |
| **Verified Fact** | No `Dockerfile`, `docker-compose.yml`, or `skills/` directory exists in the repository. | VERIFIED |
| **Environment Limitation** | `gateway/tests/test_self_improvement.py` (7 `IsolatedAsyncioTestCase` tests) and live `uvicorn` / Ollama loopback TCP calls (`127.0.0.1`) could **not** execute inside this restricted Windows sandbox because loopback socketpair creation is blocked (`socket._fallback_socketpair` blocks `ProactorEventLoop`). Therefore those 7 async tests and live TCP endpoint probes are marked **NOT VERIFIED IN THIS SANDBOX RUN** (require native host or CI verification). | NOT VERIFIED (SANDBOX) |
| **Assumption** | External optional agent SDKs (`browser-use`, `crewai`, `open-interpreter`, `openhands-sdk`) are not installed in the base Gateway environment; services fall back to bounded adapters or return HTTP `503 sdk_unavailable` as designed. | ASSUMPTION |

---

## 2. Actual vs. Target Execution Flow

Target 12-stage reference pipeline vs. actual codebase implementation:

| # | Target Stage | Actual Implementation in AI-OS | Divergence / Gap |
|---|---|---|---|
| 1 | User Request | `POST /chat`, `POST /jobs`, `POST /agency/run`, `POST /tools/local/{tool}/execute`, Web UI (`/ui`) | Split across two separate execution engines: `Orchestrator` (`/chat`, `/jobs`) vs. `AgencyManager` (`/agency/run`). No `/chat/async` alias (uses `/jobs`). |
| 2 | API Gateway | `gateway/app/main.py` (`StreamingBodyLimitMiddleware` + `request_context_middleware`) | Functional. Sets `X-Request-ID` & `X-Trace-ID`, caps body size incrementally at 1 MB. |
| 3 | Authentication | `require_principal(scope)` in `gateway/app/security/auth.py` | Functional constant-time Bearer / `X-API-Key` auth + per-key sliding-window rate limiter (`60 RPM`). |
| 4 | Intent Detection | `IntentEngine.classify(prompt)` in `gateway/app/routing/intent_engine.py` | **Divergence:** Pure deterministic regex rules in live path. `parse_llm_classification()` exists as a static helper but is **never called** by `Orchestrator` or `IntentEngine`. Session history is **not passed** to classification. |
| 5 | Context Retrieval | `memory_manager.get_history()` + optional `get_user_memory()` in `Orchestrator` | **Divergence:** `SemanticMemoryStore` (`scoped_memory`) is **never queried** by `Orchestrator` during `/chat` or `/jobs` (only exposed via `/memory/search` and local tools). |
| 6 | Planning | `TaskPlanner.build_plan()` (in `Orchestrator`) / `AgencyManager._build_plan()` (in `AgencyManager`) | **Divergence:** `TaskPlanner` builds heuristic multi-service DAGs (`autogpt`/`browser_use` parallel gatherers -> sequential builders); no LLM decomposition, no max-depth or token-budget enforcement, no replanning. |
| 7 | Permission Evaluation | `PolicyEngine.evaluate_tool_call()` in `gateway/app/security/policy.py` | **Divergence:** Evaluates coarse scope `"chat"` only, lacks explicit `ALLOW`/`ASK`/`DENY` contextual matrix (session/resource/action), and approvals are **not** cryptographically bound to a frozen action hash or expiration. |
| 8 | Dispatch | `Dispatcher.dispatch()` in `gateway/app/services/dispatcher.py` | **CRITICAL BUG (`AUD-001`):** `Orchestrator.execute_async()` calls `dispatcher.dispatch()` **without passing `owner_id` or `task_id`**, causing all principals' `agent_executions` rows to be stored under default `owner_id="local_user"`. |
| 9 | Agent Execution | External HTTP microservices (`services/*` ports `8101–8105`) OR internal `SpecialistRuntime` (14 specialists + 15 local tools) | Two disconnected execution topologies. External services are hardcoded in `services/registry.py`. |
| 10 | Result Validation | `Orchestrator._verify_step_result()` vs. `VerificationEngine` (`intelligence/verifier.py`) | **Divergence:** `Orchestrator` only checks `res.get("success") and data is not None and data.get("status") != "failed"`. Real `VerificationEngine` is only wired into `AgencyManager`. |
| 11 | Persistence | SQLite WAL (`runtime_data/ai_os.db`, Schema v5) via `Database` | **Defect (`AUD-004`, `AUD-005`):** Global `RLock` (`_tx_lock`) serializes all pooled reads & writes; `ExecutionEventBus` is 100% in-memory (lost on restart); legacy `workspace/data/ai_os.db*` files still sit inside `workspace/data/`. |
| 12 | Response Delivery | Sync JSON (`/chat`, `/agency/run`), polling (`/jobs/{id}`), SSE (`/runs/{run_id}/events`) | **Defect (`AUD-003`):** SSE has no `Last-Event-ID` replay, drops events between history read and subscribe, does not cover `/jobs`, and loses ownership checks after restart. |

---

## 3. Existing Capability Inventory (18 Modules)

| # | Capability | Primary Modules | Assigned Status | Evidence & Notes |
|---|---|---|---|---|
| 1 | **Gateway** | `gateway/app/main.py`, `gateway/app/schemas/*` | **IMPLEMENTED AND VERIFIED** | 53 endpoints, streaming 413 cap, sanitized error handlers, kill switch, `/ui`. Minor gap: no `/chat/async` compatibility route. |
| 2 | **Orchestrator** | `gateway/app/orchestration/orchestrator.py`, `gateway/app/supervisor/supervisor.py` | **IMPLEMENTED BUT DEFECTIVE** | Validated `TaskState` machine & DAG batching, but: (a) drops `owner_id`/`task_id` on `dispatcher.dispatch()` (`AUD-001`), (b) ~350 lines duplicated between `execute_sync` and `execute_async`, (c) synchronous SQLite calls block the async loop (`AUD-009`), (d) non-atomic approval re-execution (`AUD-002`). |
| 3 | **Task Planner** | `gateway/app/orchestration/task_planner.py`, `gateway/app/supervisor/planner.py` | **IMPLEMENTED BUT INCOMPLETE** | Enforces DAG cycle/unknown-dep checks and `max_plan_steps`, preserves parallel gatherers; lacks max-depth, resource/token budgets, unauthorized-capability precheck, replanning, and still keeps legacy `supervisor/planner.py` alongside `TaskPlanner`. |
| 4 | **Intent Engine** | `gateway/app/routing/intent_engine.py`, `gateway/app/supervisor/classifier.py` | **IMPLEMENTED BUT INCOMPLETE** | Strong deterministic EN/AR classifier with clause-scoped negation & injection detection (47/51 exact match on eval dataset, `0` false tool invocations). Incomplete: `parse_llm_classification()` is never wired to an LLM call, no session context input, no precision/recall/F1 benchmark harness. |
| 5 | **Dispatcher** | `gateway/app/services/dispatcher.py`, `gateway/app/services/client.py` | **IMPLEMENTED BUT DEFECTIVE** | Circuit breakers, safe lower/equal-risk fallback (`autogpt <-> crewai`), pooled `httpx.AsyncClient`. Defective: defaults `owner_id="local_user"` when omitted (`AUD-001`), dead `get_async_semaphore()` method, immediate 429 fail instead of bounded wait. |
| 6 | **Service Registry** | `gateway/app/services/registry.py`, `gateway/app/intelligence/capability_registry.py` | **IMPLEMENTED BUT INCOMPLETE** | Hardcoded 5 services in Python (`ServiceRegistry`); `CapabilityRegistry` unifies 14 specialists + 15 local tools + 5 services. Missing: YAML/config source of truth, safe hot reload, enable/disable controls, live health status updates (`ServiceConfig.status`/`last_check` never updated). |
| 7 | **Job Queue** | `gateway/app/orchestration/job_queue.py` | **IMPLEMENTED BUT DEFECTIVE** | Durable SQLite queue, exponential backoff, DLQ, startup crash recovery, scope intersection. Defective: non-atomic `claim_next_due_job()` without `BEGIN IMMEDIATE` or state-guard (`AUD-003`), no lease/worker heartbeat, unhandled `IntegrityError` race in `enqueue()` idempotency (`AUD-004`), missing `idempotent` flag on `JobCreateRequest`, no job event stream. |
| 8 | **Database & Persistence** | `gateway/app/storage/database.py` | **IMPLEMENTED BUT DEFECTIVE** | WAL mode, Schema v5 migrations, `SAVEPOINT` nesting, `backup_to()`, bounded 6-conn pool. Defective: process-wide `_tx_lock` serializes ALL pooled connections including readers (`AUD-005`), no periodic retention purge, stale `workspace/data/ai_os.db*` still present on disk (`AUD-014`). |
| 9 | **Event Bus** | `gateway/app/observability/event_bus.py` | **IMPLEMENTED BUT DEFECTIVE** | Thread-safe in-memory deque + SSE generator. Defective: 100% volatile (lost on restart), subscribe gap drops events, ignores `Last-Event-ID`, post-restart ownership bypass on unknown `run_id` (`AUD-006`), silent backpressure drop, not wired to `JobQueueManager` or `Orchestrator`. |
| 10 | **Sessions** | `gateway/app/memory/session.py` | **IMPLEMENTED AND VERIFIED** | Owner-isolated SQLite sessions, TTL expiration, character-budget trimming, message retention cap, 403 `OwnershipError` cross-owner protection. |
| 11 | **Memory** | `gateway/app/memory/semantic_memory.py`, `gateway/app/memory/session.py` | **IMPLEMENTED BUT INCOMPLETE** | Owner-isolated `user_memory` + `scoped_memory` (namespaces `project`, `preference`, `task`, `long_term`), provenance (`source_agent_id`, `source_task_id`), conflict versioning, BM25 + 3-gram cosine, `trusted=False`. Incomplete: no secret/PII filter (`AUD-011`), hard 200-doc scan ceiling (no SQLite FTS5), not integrated into `Orchestrator` context retrieval. |
| 12 | **Authentication** | `gateway/app/security/auth.py` | **IMPLEMENTED AND VERIFIED** | Constant-time `hmac.compare_digest` Bearer / `X-API-Key`, multi-principal scopes, ephemeral key stored outside `workspace/` with OS ACLs + shutdown cleanup, per-owner rate limiter. Minor gap: rate limiter buckets grow unbounded across unique keys without eviction. |
| 13 | **Authorization** | `gateway/app/security/policy.py`, `gateway/app/security/workspace_jail.py`, `gateway/app/security/url_validator.py` | **PARTIALLY IMPLEMENTED** | Strong SSRF validator, cross-platform workspace jail, owner-partitioned local tools, kill switch. Incomplete: `PolicyEngine` lacks contextual `ALLOW`/`ASK`/`DENY` rule engine across user/session/service/capability/resource/action and relies on coarse scope `"chat"`. |
| 14 | **Approval Workflow** | `gateway/app/orchestration/orchestrator.py` (`decide_approval_*`) | **IMPLEMENTED BUT DEFECTIVE** | Supports `WAITING_FOR_APPROVAL` and `approve`/`reject`. Defective: no dedicated `approvals` table, no parameter/action integrity hash, no expiration TTL, no atomic CAS against double-approve race, and approving grants blanket `approval_granted=True` across a fresh re-plan (`AUD-002`). |
| 15 | **Agent Integrations** | `services/{autogpt,browser-use,crewai,open-interpreter,openhands}`, `services/common/service_runtime.py`, `gateway/app/agency/*` | **IMPLEMENTED AND VERIFIED** | Shared `ServiceRuntimeGuard` enforces internal token, workspace jail, concurrency lock, cancellation, and SSRF controls. 14 internal specialists + 15 local tools verified by 72 sync tests + 3 OpenHands tests. Note: optional third-party SDKs require separate installation. |
| 16 | **Observability** | `gateway/app/observability/{metrics,circuit_breaker,event_bus}.py`, `gateway/app/core/logger.py` | **IMPLEMENTED BUT INCOMPLETE** | Structured JSON logs with redaction, `X-Request-ID`/`X-Trace-ID`, JSON & Prometheus `/metrics`, `agent_executions` table. Incomplete: no OpenTelemetry compatibility, no retry/cancellation/failure-class metrics, no model token/cost tracking, log redaction only checks exact key names (misses secrets embedded in string values). |
| 17 | **Configuration** | `gateway/app/config.py`, `.env.example` | **IMPLEMENTED BUT INCOMPLETE** | Centralized `GatewaySettings`, env validation, `fast_model`/`reasoning_model` tiers, `/config/safe`. Incomplete: role-specific model vars (`CLASSIFIER_MODEL`, `PLANNER_MODEL`, `AGENT_MODEL`) not differentiated, no config schema versioning or safe reload, `ModelScheduler` caches config values at `__init__` (ignores `settings.reload()`). |
| 18 | **Testing Infrastructure** | `gateway/tests/*`, `.github/workflows/ci.yml`, `scripts/verify_system.py` | **IMPLEMENTED BUT INCOMPLETE** | Dual-OS CI (`ubuntu-latest`, `windows-latest`, Python 3.11 & 3.12), 79 Gateway + 8 TaskFlow + 3 OpenHands tests. Incomplete: no `ruff` linter, no `mypy` type checking, no concurrency/race stress tests for job claiming or approvals, no security dependency scanner (`pip-audit`), no AI eval metric suite (precision/recall/F1/latency). |
| — | **Skills Architecture** *(Workstream F)* | *(none)* | **NOT IMPLEMENTED** | No `skills/` directory, no `SKILL.md` parser/validator, no dynamic discovery, no permission-separated skill activation or verification pipeline. |

---

## 4. Architecture Analysis

### 4.1 Current System Architecture

```mermaid
flowchart TB
    Client["Client / Web Console (/ui)"] -->|"Bearer / X-API-Key"| MW["ASGI StreamingBodyLimit + RequestContext Middleware"]
    MW --> API["FastAPI Gateway (53 Endpoints)"]

    API -->|"POST /chat"| Orch["Orchestrator (Sync + Async State Machine)"]
    API -->|"POST /jobs"| JQ["JobQueueManager (Single Worker Thread)"]
    API -->|"POST /agency/run"| Agency["AgencyManager (14 Specialists)"]
    API -->|"POST /tools/local/*"| Tools["LocalToolExecutor (15 Jailed Tools)"]
    API -->|"GET /runs/{id}/events"| Bus["ExecutionEventBus (In-Memory Only!)"]

    JQ -->|"asyncio.run()"| Orch
    Orch --> Intent["IntentEngine (Regex Rules Only)"]
    Orch --> Planner["TaskPlanner (Heuristic DAG)"]
    Orch --> Policy["PolicyEngine (Scope/Jail/SSRF/Approval)"]
    Orch --> Disp["Dispatcher (CircuitBreaker + Limiter)"]
    Disp -->|"HTTP + Internal Token"| Svcs["External Agent Services (8101-8105)"]
    Orch -->|"Direct Chat"| Ollama["Local Ollama (qwen3:8b)"]

    Agency --> Dec["DecisionEngine"]
    Agency --> Ver["VerificationEngine"]
    Agency --> Sched["ModelScheduler (Semaphore=1)"]
    Agency --> Tools
    Agency --> Bus
    Sched --> Ollama

    Orch --> DB["SQLite WAL (runtime_data/ai_os.db v5, Global _tx_lock!)"]
    JQ --> DB
    Agency --> DB
    Policy --> DB
    Tools --> WS["Owner-Partitioned Workspace (workspace/owners/<slug>)"]
```

### 4.2 Component Responsibility & Ownership Map

| Layer | Owner Module(s) | Owned Data / State |
|---|---|---|
| Edge / HTTP | `gateway/app/main.py`, `schemas/*` | HTTP contracts, middleware, kill-switch check |
| Auth & Rate Limit | `gateway/app/security/auth.py` | Principals, scopes, token fingerprints, sliding-window buckets |
| Security Controls | `security/{policy,sandbox,url_validator,workspace_jail}.py` | Policy decisions, allowlisted subprocesses, SSRF rules, workspace jail |
| Routing & Planning | `routing/intent_engine.py`, `orchestration/task_planner.py`, `supervisor/*` *(legacy wrappers)* | `IntentDecision`, `ExecutionPlan` DAG |
| Execution Engines | `orchestration/orchestrator.py` **AND** `agency/manager.py` | `tasks` table vs. `agency_runs` table *(dual orchestrator split)* |
| Async Jobs | `orchestration/job_queue.py` | `jobs`, `dead_letter_jobs` tables |
| Intelligence | `intelligence/{capability_registry,decision_engine,verifier}.py` | `decision_records` table, capability catalog, verification reports |
| Memory & Sessions | `memory/{session,semantic_memory}.py` | `sessions`, `session_messages`, `user_memory`, `scoped_memory` |
| External Dispatch | `services/{registry,dispatcher,client}.py` | Hardcoded service configs, circuit breakers, `agent_executions` |
| Observability | `observability/{event_bus,metrics,circuit_breaker}.py`, `core/logger.py` | In-memory events, HTTP/service counters, JSON logs |
| Self-Improvement | `services/self_improvement.py` | Staged diff workspace, allowlisted test runs, atomic promotion |

### 4.3 Job Lifecycle Diagram (Current vs. Missing Guards)

```mermaid
stateDiagram-v2
    [*] --> QUEUED: enqueue() [TOCTOU race on idempotency_key!]
    QUEUED --> RUNNING: claim_next_due_job() [NO BEGIN IMMEDIATE / NO state guard!]
    RETRY_SCHEDULED --> RUNNING: claim_next_due_job()
    RUNNING --> COMPLETED: _finish_job() [can overwrite CANCELLED!]
    RUNNING --> WAITING_FOR_APPROVAL: _finish_job()
    RUNNING --> RETRY_SCHEDULED: _handle_failure(retryable & attempts < max)
    RUNNING --> DEAD_LETTER: _handle_failure(exhausted or non-retryable)
    RUNNING --> INTERRUPTED_NEEDS_REVIEW: recover_interrupted_jobs(idempotent=False)
    QUEUED --> CANCELLED: cancel_job()
    RUNNING --> CANCELLED: cancel_job()
    RETRY_SCHEDULED --> CANCELLED: cancel_job()
    WAITING_FOR_APPROVAL --> CANCELLED: cancel_job()
    DEAD_LETTER --> [*]
    COMPLETED --> [*]
    CANCELLED --> [*]
```

### 4.4 API Contract Inventory (53 Application Endpoints)

- **Public (4):** `GET /`, `GET /ui`, `GET /health`, `GET /ready`
- **Discovery, Config & Observability (`services` scope, 12):** `GET /services`, `GET /services/health`, `GET /tools`, `GET /tools/local`, `GET /capabilities`, `GET /agency/agents`, `GET /model/scheduler`, `GET /metrics`, `GET /config/safe`, `GET /security/status`, `GET /workspace`, `GET /workspace/files`, `GET /audit`, `GET /admin/kill-switch` *(14 total)*
- **Admin (`approvals` scope, 1):** `POST /admin/kill-switch`
- **Chat, Agency & Local Tools (`chat` scope, 3):** `POST /chat`, `POST /agency/run`, `POST /tools/local/{tool_name}/execute`
- **Jobs, Tasks, Runs & Decisions (`tasks` scope, 14):** `POST /jobs`, `GET /jobs`, `GET /jobs/dlq`, `GET /jobs/{job_id}`, `POST /jobs/{job_id}/cancel`, `GET /tasks`, `GET /tasks/{task_id}`, `POST /tasks/{task_id}/cancel`, `GET /executions`, `GET /agency/runs`, `GET /agency/runs/{run_id}`, `POST /agency/runs/{run_id}/cancel`, `GET /decisions`, `GET /runs/{run_id}/events`, `GET /runs/{run_id}/events/history` *(15 total)*
- **Approvals (`approvals` scope, 1):** `POST /tasks/{task_id}/approve`
- **Sessions & Memory (`memory` scope, 12):** `GET /sessions`, `POST /sessions`, `GET /sessions/{session_id}/messages`, `DELETE /sessions/{session_id}`, `GET /memory`, `POST /memory`, `DELETE /memory`, `DELETE /memory/{key}`, `POST /memory/scoped`, `GET /memory/scoped`, `GET /memory/search`, `DELETE /memory/scoped/{memory_id}`
- **Artifacts (`artifacts` scope, 2):** `GET /artifacts`, `DELETE /artifacts/{artifact_id}`
- **Self-Improvement (`self_improvement` scope, 1):** `POST /self-improvement`

### 4.5 Architectural Bottlenecks & Code Smells

1. **Global SQLite Lock (`AUD-005`):** `Database.connection()` holds `self._tx_lock` across the entire transaction lifetime, nullifying both SQLite WAL concurrent readers and the 6-connection pool.
2. **Blocking SQLite in Async Path (`AUD-009`):** `Orchestrator.execute_async()` calls synchronous SQLite methods directly on the FastAPI event loop thread.
3. **Dual Orchestration Split (`AUD-012`):** `Orchestrator` (external services, `/chat`, `/jobs`) and `AgencyManager` (14 internal specialists, `/agency/run`) duplicate DAG scheduling, cancellation, verification, and persistence without sharing a unified execution/event pipeline.
4. **Sync/Async Code Duplication (`AUD-015`):** `Orchestrator.execute_sync` (332 lines) and `Orchestrator.execute_async` (266 lines) duplicate identical planning, policy, and verification logic.
5. **Legacy Wrapper Modules:** `gateway/app/supervisor/{supervisor,classifier,planner}.py` and unused `gateway/app/managers/__init__.py` add indirection without unique ownership.

---

## 5. Findings Catalog

### AUD-001 — Cross-Owner Execution Record Leakage in Dispatcher (`P0 — Critical`)
- **Affected Files:** `gateway/app/orchestration/orchestrator.py:751-756`, `gateway/app/services/dispatcher.py:121,176-188`
- **Evidence:** `Orchestrator.execute_async()` calls `self._dispatcher.dispatch(step.assigned_agent_or_tool, payload, timeout=step.timeout_seconds, request_id=req_id)` without passing `owner_id` or `task_id`. `Dispatcher.dispatch()` defaults `owner_id: str = "local_user"`.
- **Root Cause:** Missing caller propagation between `Orchestrator` and `Dispatcher`.
- **Consequence:** Every multi-principal agent execution (`alice`, `bob`, etc.) is stored in `agent_executions` under `local_user`, leaking execution metadata across principals (IDOR/tenant leak) and hiding users' own executions in `GET /executions`.
- **Remediation:** Require explicit `owner_id` (no silent `"local_user"` default in production calls) and pass `owner_id=principal.owner_id, task_id=task_id, job_id=job_id, trace_id=req_id` from `Orchestrator`.
- **Dependencies:** None.
- **Verification Method:** Multi-principal integration test dispatching as `alice` and verifying `GET /executions` returns records only for `alice` and never for `local_user` or `bob`.

### AUD-002 — Unbound, Non-Expiring, Replay-Prone Approval Workflow (`P0 — Critical`)
- **Affected Files:** `gateway/app/orchestration/orchestrator.py:835-900`, `gateway/app/security/policy.py:118-126`, `gateway/app/storage/database.py:61-79`
- **Evidence:** `decide_approval_async()` checks `task["state"] == "WAITING_FOR_APPROVAL"` without an atomic DB compare-and-swap, has no `expires_at`, stores no cryptographic hash of the proposed action/arguments, and calls `execute_async(..., approved_task_id=task_id)` which re-classifies and re-plans from scratch with blanket `approval_granted=True`.
- **Root Cause:** Approval state was folded into a single string column on `tasks` instead of an immutable, action-bound `approvals` record.
- **Consequence:** (1) Concurrent `POST /tasks/{id}/approve` requests can double-execute a destructive action; (2) stale approvals never expire; (3) plan drift or multi-step expansion inherits blanket approval for unreviewed actions.
- **Remediation:** Add Schema v6 `approvals` table (`approval_id`, `task_id`, `owner_id`, `session_id`, `action_name`, `capability`, `params_hash`, `risk_level`, `status`, `expires_at`, `decided_at`, `decided_by`), bind execution strictly to the frozen approved action/plan hash, enforce atomic CAS transition (`pending -> consumed/rejected/expired`), and reject any mismatch or expiry.
- **Dependencies:** `AUD-005` (SQLite atomic transaction helper).
- **Verification Method:** Concurrency test (parallel double-approve -> exactly 1 execution, 1 HTTP 409), expiration test, parameter-tampering hash mismatch test.

### AUD-003 — Non-Atomic Job Claiming, Missing Lease/State-Transition Guards, & Cancellation Overwrite (`P0 — Critical`)
- **Affected Files:** `gateway/app/orchestration/job_queue.py:246-357`
- **Evidence:** `claim_next_due_job()` runs `SELECT` then `UPDATE jobs SET state = 'RUNNING' WHERE job_id = ?` without `BEGIN IMMEDIATE` and without `AND state IN ('QUEUED', 'RETRY_SCHEDULED')`. `_finish_job()` and `_handle_failure()` update `WHERE job_id = ?` without `AND state = 'RUNNING'`, allowing a finishing worker to overwrite `CANCELLED`. No `worker_id` or `lease_expires_at` exists for stalled-worker recovery. `JobCreateRequest` omits `idempotent: bool`.
- **Root Cause:** Optimistic single-worker SQLite assumptions without atomic state-machine SQL predicates or lease expiration.
- **Consequence:** Double execution under multi-worker/concurrent claim, lost cancellations, and permanently stuck `RUNNING` jobs if a worker stalls without process restart.
- **Remediation:** Add `BEGIN IMMEDIATE` transaction mode in `Database`, enforce `WHERE job_id = ? AND state IN (...)` + explicit `VALID_JOB_TRANSITIONS` state machine, add `worker_id` and `lease_expires_at` columns (Schema v6) with stale-lease reclamation, and expose `idempotent` on `JobCreateRequest` and `/chat/async`.
- **Dependencies:** `AUD-005`.
- **Verification Method:** Multi-threaded concurrent `claim_next_due_job()` test (10 threads claiming 1 job -> exactly 1 winner), mid-flight cancel vs. finish race test, lease expiration recovery test.

### AUD-004 — Idempotency Key TOCTOU Crash (`500 IntegrityError`) in `JobQueueManager.enqueue()` (`P1 — High`)
- **Affected Files:** `gateway/app/orchestration/job_queue.py:78-119`, `gateway/app/storage/database.py:182-184`
- **Evidence:** `enqueue()` queries for `idempotency_key` in one connection, exits, and inserts in a second connection. The DB enforces `UNIQUE INDEX idx_jobs_owner_idempotency`, so concurrent duplicate submissions raise unhandled `sqlite3.IntegrityError`.
- **Root Cause:** Check-then-act across two separate transactions without catching `IntegrityError`.
- **Consequence:** Concurrent retries with the same `idempotency_key` fail with HTTP 500 instead of returning `deduplicated: True`.
- **Remediation:** Catch `sqlite3.IntegrityError` (or perform atomic lookup-and-insert under `BEGIN IMMEDIATE`) and return the existing job with `deduplicated=True`.
- **Dependencies:** `AUD-003`.
- **Verification Method:** Parallel `enqueue()` stress test with identical `(owner_id, idempotency_key)` asserting zero errors and identical `job_id`.

### AUD-005 — Global `_tx_lock` Serializes All SQLite Pooled Connections (`P1 — High`)
- **Affected Files:** `gateway/app/storage/database.py:256,346-378`
- **Evidence:** `with self._tx_lock:` wraps the entire `connection()` context manager, holding a process-wide `RLock` for every read and write.
- **Root Cause:** Defensive locking carried over when introducing the 6-connection pool.
- **Consequence:** All concurrent HTTP reads (`/jobs`, `/tasks`, `/memory`, `/health`/`/ready`) block behind any in-flight SQLite transaction; pool concurrency is effectively `1`.
- **Remediation:** Remove global lock from read-only / normal pooled checkouts, rely on SQLite WAL + `busy_timeout=5000` for concurrent readers, and provide an explicit `write_transaction()` (`BEGIN IMMEDIATE`) context manager with bounded retry on `SQLITE_BUSY`.
- **Dependencies:** None.
- **Verification Method:** Concurrent reader/writer benchmark & contention test verifying parallel readers proceed without blocking while writes remain atomic.

### AUD-006 — Volatile Event Bus, Subscribe Race, Missing `Last-Event-ID`, & Post-Restart Ownership Gap (`P1 — High`)
- **Affected Files:** `gateway/app/observability/event_bus.py:44-142`, `gateway/app/main.py:638-664`
- **Evidence:** Events live only in `self._history` in RAM; `stream_sse()` reads history then subscribes (losing intervening events); `Last-Event-ID` is unsupported; after restart `_run_owners` is empty so `get_history()` does not raise `PermissionError` for another principal's `run_id`; `JobQueueManager` and `Orchestrator` emit zero events.
- **Root Cause:** In-memory MVP event bus not backed by SQLite `execution_events` persistence or DB ownership verification.
- **Consequence:** Reconnecting SSE clients lose events, restarts wipe stream history, `/jobs` has no SSE stream, and cross-principal subscription is not denied after restart.
- **Remediation:** Persist canonical events to SQLite `execution_events` (monotonic `seq` ID, `stream_id`, `owner_id`, `stage`, `event_type`, `payload_json`, `created_at`), verify ownership against `jobs` / `agency_runs` / `execution_events`, subscribe *before* cursor query with deduplication, support `Last-Event-ID` replay, add `/jobs/{job_id}/events` SSE endpoint, and emit lifecycle events from `JobQueueManager` and `Orchestrator`.
- **Dependencies:** `AUD-003`, `AUD-005`.
- **Verification Method:** Restart-persistence replay test, `Last-Event-ID` resume test, cross-owner 403 test after bus re-instantiation, heartbeat & backpressure test.

### AUD-007 — Missing Contextual `ALLOW`/`ASK`/`DENY` Permission Model (`P1 — High`)
- **Affected Files:** `gateway/app/security/policy.py:37-136`, `gateway/app/orchestration/orchestrator.py:350-362,658-670`
- **Evidence:** `PolicyEngine` only checks a single `required_scope="chat"` string and risk level; it does not evaluate `(user, session, service, capability, resource, action, risk_level)` or deny-by-default for unmapped capabilities.
- **Root Cause:** Early V2 policy checks were scoped to tool arguments and coarse endpoint scopes.
- **Consequence:** Any principal with `"chat"` scope can attempt any tool/service capability without fine-grained policy rules or session/resource denial policies.
- **Remediation:** Extend `PolicyEngine` with explicit `PolicyEffect` (`ALLOW`, `ASK`, `DENY`), deny-by-default when no policy/capability matches, and contextual evaluation over `(principal, session_id, service, capability, resource, action, risk_level)`.
- **Dependencies:** `AUD-002`.
- **Verification Method:** Policy matrix unit & API tests verifying deny-by-default, explicit `DENY` overrides, `ASK` -> bound approval record, and `ALLOW` audit logging.

### AUD-008 — Hybrid Intent Engine LLM Hook Unwired & Missing Context-Aware Classification (`P2 — Medium`)
- **Affected Files:** `gateway/app/routing/intent_engine.py:365,564`, `gateway/app/orchestration/orchestrator.py:314,631`, `gateway/tests/data/routing_eval_dataset.json`
- **Evidence:** `IntentEngine.classify(prompt)` takes no session history; `parse_llm_classification()` is never called in live execution; baseline exact-intent match on `routing_eval_dataset.json` is **47/51 (92.2%)** with no precision/recall/F1 or latency benchmark.
- **Root Cause:** Hybrid LLM classification path was stubbed at the schema-parser boundary only.
- **Consequence:** Ambiguous or multi-turn Arabic/English follow-ups ("now summarize that CSV", "احفظه في ملف") cannot use session context or bounded LLM disambiguation.
- **Remediation:** Accept bounded recent session context in `IntentEngine.classify()`, wire optional `ModelScheduler` (`fast`/`CLASSIFIER_MODEL`) fallback ONLY for ambiguous/low-confidence cases (with deterministic fallback on timeout/unavailability and policy invariants preserved), and add an EN/AR evaluation harness reporting accuracy, precision, recall, F1, false tool-execution rate, and latency.
- **Dependencies:** `AUD-013`.
- **Verification Method:** Comparative baseline vs. hybrid evaluation test on expanded EN/AR dataset + malformed LLM output & Ollama-offline fallback tests.

### AUD-009 — Synchronous SQLite & Subprocess I/O Inside Async Request Handlers (`P1 — High`)
- **Affected Files:** `gateway/app/orchestration/orchestrator.py:601-830`, `gateway/app/main.py:409-426,530-575`
- **Evidence:** `execute_async()` calls synchronous SQLite reads/writes directly on the `asyncio` event loop; `JobQueueManager` spawns `asyncio.run()` inside a single daemon thread.
- **Root Cause:** Direct invocation of synchronous `Database` methods from `async def` routes/orchestrator methods.
- **Consequence:** Under concurrent load, slow disk flushes or lock contention stall the FastAPI event loop, increasing p99 latency and delaying SSE heartbeats.
- **Remediation:** Offload blocking DB/file operations in hot async paths via `asyncio.to_thread` (or unify sync/async helpers cleanly) after lifting the global `_tx_lock` (`AUD-005`).
- **Dependencies:** `AUD-005`.
- **Verification Method:** Concurrent async load test verifying `/health` and SSE heartbeats remain responsive while heavy DB/chat operations execute.

### AUD-010 — Hardcoded Service Registry Without YAML/Safe Reload or Live Health Tracking (`P2 — Medium`)
- **Affected Files:** `gateway/app/services/registry.py:12-141`, `gateway/app/intelligence/capability_registry.py:90-114`
- **Evidence:** All 5 services are hardcoded in `ServiceRegistry.__init__`; `ServiceConfig.status` and `last_check` are never updated; no YAML config loading, validation, versioning, or atomic reload exists.
- **Root Cause:** Static V2 registry design.
- **Consequence:** Adding/disabling services or changing endpoints requires Python code edits and Gateway restart; `CapabilityRegistry` permanently reports external service adapters as `health_status="unknown"`.
- **Remediation:** Support optional validated config file (YAML/JSON single source of truth with built-in default fallback), atomic validate-before-swap reload, enable/disable controls, and update `status`/`last_check` from health probes while keeping secrets strictly in env vars.
- **Dependencies:** None.
- **Verification Method:** Invalid config rejection test (verifying existing registry remains untouched on bad reload), enable/disable toggle test, health status propagation test.

### AUD-011 — Memory Secret Filtering Missing, 200-Item Search Cap, & Unwired Orchestrator Retrieval (`P2 — Medium`)
- **Affected Files:** `gateway/app/memory/semantic_memory.py:73-265`, `gateway/app/memory/session.py:230-270`, `gateway/app/orchestration/orchestrator.py:270,603`
- **Evidence:** Neither `SemanticMemoryStore.upsert()` nor `MemoryManager.save_user_memory()` filters API keys/passwords/tokens; `search()` loads at most `limit=200` items in Python (no SQLite FTS5); `Orchestrator` never queries `semantic_memory`.
- **Root Cause:** MVP lexical store prioritized zero-RAM footprint without FTS5 or secret scrubbing.
- **Consequence:** Secrets could be persisted in memory tables; memories older than the 200 most recent become unsearchable; scoped project/preference memory is unused during `/chat`.
- **Remediation:** Add deterministic secret/credential scrubbing before memory writes, add SQLite FTS5 virtual table + triggers (Schema v6/v7) for scalable lexical search, wire bounded untrusted memory retrieval into `Orchestrator` context (opt-in/policy-guarded), and schedule periodic `purge_expired()`.
- **Dependencies:** `AUD-005`.
- **Verification Method:** Secret-rejection/redaction memory test, >250-item FTS5 retrieval test, cross-owner isolation & prompt-injection untrusted-data framing test.

### AUD-012 — Missing Skills Architecture (`P3 — Enhancement` / Workstream F)
- **Affected Files:** *(not yet implemented)*
- **Evidence:** No `skills/` directory, `SKILL.md` parser, capability declaration validator, or skill lifecycle exists.
- **Root Cause:** Workstream F has not been started.
- **Consequence:** Reusable domain instructions and workflows cannot be discovered, validated, versioned, or permission-gated without hardcoding Python specialists.
- **Remediation:** Implement `skills/` loader with strict `SKILL.md` YAML frontmatter schema, version/capability declarations, explicit separation between skill instructions and execution permissions, and a validation/test gate before activating generated skills.
- **Dependencies:** `AUD-007`, `AUD-010`.
- **Verification Method:** Valid/invalid `SKILL.md` schema tests, privilege-escalation refusal test (skill cannot grant tools/permissions), unverified generated skill activation-block test.

### AUD-013 — Model Configuration & Telemetry Gaps (`P2 — Medium`)
- **Affected Files:** `gateway/app/config.py:55-68`, `gateway/app/orchestration/model_scheduler.py:84-110,342-376`, `gateway/app/services/client.py:187-227`
- **Evidence:** `ModelScheduler` caches `default_model`/`fast_model`/`reasoning_model` at import time (ignoring `settings.reload()`); Ollama response token counts (`prompt_eval_count`, `eval_count`) are discarded; no per-role config (`CLASSIFIER_MODEL`, `PLANNER_MODEL`, `AGENT_MODEL`) or bounded retry on transient model errors.
- **Root Cause:** Early single-model Ollama integration.
- **Consequence:** Cannot track token usage/cost budgets or configure distinct small vs. reasoning models cleanly per role.
- **Remediation:** Support role-based env overrides following existing conventions (`AI_OS_CLASSIFIER_MODEL`, `AI_OS_PLANNER_MODEL`, `AI_OS_AGENT_MODEL`, defaulting to `OLLAMA_MODEL`), capture Ollama token counts & error classifications in `InferenceResult` & `/metrics`, and enforce per-task model-call/token budgets.
- **Dependencies:** None.
- **Verification Method:** Model config override tests, token telemetry test, timeout/malformed-output/fallback tests.

### AUD-014 — Legacy SQLite Database Files Remaining Inside `workspace/data/` (`P1 — High`)
- **Affected Files:** `workspace/data/ai_os.db`, `workspace/data/ai_os.db-wal`, `workspace/data/ai_os.db-shm`
- **Evidence:** Repository inspection confirmed live legacy SQLite files still reside inside `workspace/data/` even though `settings.db_path` defaults to `runtime_data/ai_os.db`.
- **Root Cause:** Historical V1 database artifacts were left on disk after relocating the default path to `runtime_data/`.
- **Consequence:** Increases risk of confusion or accidental exposure if any external script/tool inspects `workspace/data/`.
- **Remediation:** Archive/remove stale `workspace/data/ai_os.db*` during controlled cleanup and keep `workspace/data` blocked in `WorkspaceJail`.
- **Dependencies:** None.
- **Verification Method:** Filesystem assertion confirming no `.db` files exist under `workspace/`.

### AUD-015 — Orchestrator Sync/Async Duplication & Missing DAG Resource/Budget Controls (`P2 — Medium`)
- **Affected Files:** `gateway/app/orchestration/orchestrator.py:234-834`, `gateway/app/orchestration/task_planner.py:45-186`
- **Evidence:** `execute_sync` and `execute_async` duplicate ~300 lines; `TaskPlanner` lacks max depth, overall execution timeout enforcement, global concurrency cap across parallel steps, and `VerificationEngine` integration.
- **Root Cause:** Incremental feature additions across V1–V2 phases.
- **Consequence:** Bug fixes risk diverging between sync and async paths; multi-step tasks lack overall time/concurrency/depth budgets and rely on weak result verification.
- **Remediation:** Extract shared planning/policy/verification helpers, enforce `max_plan_depth`, `max_concurrent_steps`, overall `max_task_timeout_seconds`, and wire `VerificationEngine` into `Orchestrator`.
- **Dependencies:** `AUD-001`, `AUD-002`, `AUD-007`.
- **Verification Method:** DAG cycle/depth/unknown-dep/unauthorized-capability validation tests, timeout & partial-failure isolation tests.

### AUD-016 — Observability, Log Redaction, & Rate-Limiter Memory Hygiene (`P2 — Medium`)
- **Affected Files:** `gateway/app/core/logger.py:14-26`, `gateway/app/observability/metrics.py`, `gateway/app/security/auth.py:159-185`
- **Evidence:** `redact_dict()` only redacts matching dict keys (not Bearer tokens/secrets embedded in free-text strings); `metrics.py` lacks job retry/cancellation/failure-class counters and OTel-compatible span export hooks; `SlidingWindowRateLimiter._buckets` never evicts idle keys.
- **Root Cause:** Minimalist observability implementation.
- **Consequence:** Secret leakage risk in error messages/logs; bounded-RAM degradation over long uptimes from stale rate-limit keys; limited diagnosis of retry storms.
- **Remediation:** Add regex secret scrubbing on string values in `logger.py`, evict stale buckets in `SlidingWindowRateLimiter`, add retry/cancellation/failure-classification metrics, and expose clean OTel hook interface (without mandatory heavy SDK dependency).
- **Dependencies:** None.
- **Verification Method:** Log redaction unit tests with embedded Bearer/API keys, rate-limiter bucket eviction test, Prometheus metrics contract test.

### AUD-017 — Missing Linting, Type-Checking, & Concurrency/Race Test Gates in CI (`P2 — Medium`)
- **Affected Files:** `.github/workflows/ci.yml`, `gateway/pyproject.toml`
- **Evidence:** CI runs `compileall`, `node --check`, and `pytest`, but no `ruff`, `mypy`, or concurrency stress tests.
- **Root Cause:** Static analysis tools were not added to dev dependencies or CI workflow.
- **Consequence:** Subtle type bugs, unused code (`supervisor/*`, `get_async_semaphore`), and concurrency regressions are not caught automatically.
- **Remediation:** Add `ruff` (lint/format) and targeted `mypy` checks to dev dependencies & CI, plus dedicated concurrency/recovery/security regression test suites.
- **Dependencies:** None.
- **Verification Method:** CI workflow green with lint + type-check + concurrency test suites passing.

### AUD-018 — Documentation Fragmentation (`P3 — Enhancement`)
- **Affected Files:** `docs/engineering/*`, missing `docs/{ARCHITECTURE,SECURITY,API,TESTING,IMPLEMENTATION_ROADMAP}.md`, `CHANGELOG.md`
- **Evidence:** Eight historical notes exist under `docs/engineering/`, while canonical root docs mandated for maintainability do not yet exist.
- **Root Cause:** Rapid multi-phase V2 evolution documented in ad-hoc progress reports.
- **Consequence:** Onboarding and contract verification require reading source code instead of authoritative synced docs.
- **Remediation:** Consolidate and maintain canonical `docs/` suite synchronized with each completed batch.
- **Dependencies:** Ongoing with every implementation batch.
- **Verification Method:** Doc-to-code route/schema parity check.

---

## 6. Dependency Conflicts Check

All 6 `pyproject.toml` files (`gateway` + 5 `services/*`) were audited:
- **Version Alignment:** Zero conflicting version pins (`requires-python >= 3.11`, `fastapi >= 0.115.0`, `pydantic >= 2.9.0`, `uvicorn >= 0.30.0`, `python-dotenv >= 1.0.0`, `httpx >= 0.27.0`).
- **Minor Gaps:** `services/autogpt/` lacks `.python-version` and `uv.lock`; `gateway/pyproject.toml` dev extras omit `ruff` and `mypy`; `PyYAML` is not installed (evaluate stdlib JSON or optional `pyyaml` for Workstream G).

---

## 7. Prioritized Engineering Roadmap

| Batch | Priority | Scope & Workstreams | Findings Addressed | Risk |
|---|---|---|---|---|
| **Batch 1 (Proposed Next)** | **P0 + P1** | Execution Reliability, Owner Isolation, Atomic Approvals, & Durable Event Bus (Workstreams A & D foundation) | `AUD-001`, `AUD-002`, `AUD-003`, `AUD-004`, `AUD-005`, `AUD-006`, `AUD-014` | Medium (DB Schema v6 additive migration; zero breaking API changes) |
| **Batch 2** | **P1** | Contextual `ALLOW`/`ASK`/`DENY` Policy Engine, Async Non-Blocking I/O, & Orchestrator Hardening (Workstreams C & D) | `AUD-007`, `AUD-009`, `AUD-015` | Medium |
| **Batch 3** | **P2** | Hybrid Context-Aware Intent Engine + EN/AR Evaluation Suite & Model Telemetry (Workstream B + Section 5) | `AUD-008`, `AUD-013` | Low-Medium |
| **Batch 4** | **P2** | Memory Secret Filtering, SQLite FTS5 Search, Retention Scheduler, & Orchestrator Context Injection (Workstream E) | `AUD-011` | Low-Medium |
| **Batch 5** | **P2** | Dynamic Validated Service Registry (YAML/JSON + Safe Reload + Live Health) & Observability/Hygiene (Workstreams G & H) | `AUD-010`, `AUD-016` | Low |
| **Batch 6** | **P2 + P3** | Permission-Separated Skills Architecture (`SKILL.md` discovery, schema/security/test gates) + CI Static Analysis & Canonical Docs (Workstream F + QA) | `AUD-012`, `AUD-017`, `AUD-018` | Low |

---

## 8. Proposed First Implementation Batch (Batch 1 — Awaiting Authorization)

### Goal
Eliminate all **P0 Critical** security/reliability defects and establish a rock-solid, crash-safe, concurrent execution and event-streaming foundation without breaking any existing API contract.

### Exact Scope
1. **Fix `AUD-001` (Dispatcher Owner Propagation):** Pass `owner_id`, `task_id`, `job_id`, `trace_id` from `Orchestrator` into `Dispatcher.dispatch()`; enforce explicit `owner_id` so multi-principal `agent_executions` can never leak into `local_user`.
2. **Fix `AUD-005` (SQLite Concurrency & Atomic Write Transactions):** Remove process-wide `_tx_lock` from pooled read checkouts; add `db.write_transaction()` (`BEGIN IMMEDIATE` with bounded busy retry) while preserving `SAVEPOINT` nesting and WAL concurrent reads.
3. **Fix `AUD-003` & `AUD-004` (Atomic Job Queue State Machine, Leases, Idempotency, & `/chat/async`):**
   - Additive SQLite **Schema v6** migration: add `worker_id` & `lease_expires_at` to `jobs`; add `approvals` table; add `execution_events` table.
   - Make `claim_next_due_job()` atomic (`BEGIN IMMEDIATE` + `WHERE job_id = ? AND state IN ('QUEUED','RETRY_SCHEDULED')`).
   - Enforce `VALID_JOB_TRANSITIONS` and state-guarded updates so `CANCELLED` can never be overwritten by `COMPLETED`/`FAILED`.
   - Handle `sqlite3.IntegrityError` in `enqueue()` cleanly for concurrent idempotency deduplication.
   - Reclaim expired leases automatically in the worker loop (respecting `idempotent` flag -> `INTERRUPTED_NEEDS_REVIEW` vs. `RETRY_SCHEDULED`).
   - Add `idempotent: bool = True` to `JobCreateRequest` and expose compatible `POST /chat/async` endpoint (preserving `POST /chat` and `POST /jobs` unchanged).
4. **Fix `AUD-002` (Action-Bound, Expiring, Atomic Approvals):**
   - Persist proposed high-risk actions in `approvals` with `params_hash` (SHA-256 of canonical action + arguments), `owner_id`, `session_id`, `capability`, `expires_at`, and atomic CAS (`pending -> approved/rejected/expired`).
   - Invalidate approval if action/plan parameters drift or expire; reject concurrent double-approve with HTTP `409`.
5. **Fix `AUD-006` (Durable Event Bus & Authenticated SSE with `Last-Event-ID`):**
   - Back `ExecutionEventBus` with SQLite `execution_events` table (`seq` monotonic event ID).
   - Verify stream ownership against durable DB tables (`jobs`, `agency_runs`, `execution_events`) so ownership survives restarts.
   - Subscribe live queue *before* reading backlog to eliminate drop race; support `Last-Event-ID` header replay and emit job lifecycle events (`GET /jobs/{job_id}/events`, preserving `GET /runs/{run_id}/events`).

### Files Likely Affected in Batch 1
- `gateway/app/storage/database.py` (Schema v6 additive migration, `write_transaction()`, lock decoupling)
- `gateway/app/orchestration/job_queue.py` (atomic claiming, leases, transition guards, `IntegrityError` dedup, event emission)
- `gateway/app/orchestration/orchestrator.py` (owner propagation to dispatcher, action-bound approval creation/consumption, event emission)
- `gateway/app/services/dispatcher.py` (explicit `owner_id` handling)
- `gateway/app/observability/event_bus.py` (SQLite persistence, `Last-Event-ID`, zero-drop subscribe order, DB ownership check)
- `gateway/app/schemas/request.py` (`idempotent` field on `JobCreateRequest`, `AsyncChatRequest`)
- `gateway/app/main.py` (`POST /chat/async`, `GET /jobs/{job_id}/events`, `Last-Event-ID` header wiring)
- `gateway/tests/test_batch1_reliability_and_approvals.py` *(new concurrency, recovery, SSE replay, IDOR, and approval-binding tests)*

### Batch 1 Acceptance Criteria
1. All existing 72 sync tests + 8 TaskFlow + 3 OpenHands + `verify_system.py` remain 100% passing (zero regressions).
2. `POST /chat` and `POST /jobs` preserve 100% backward-compatible request/response contracts; `POST /chat/async` returns `202 Accepted` with durable `job_id`.
3. 10 concurrent threads calling `claim_next_due_job()` on 1 queued job produce **exactly 1 claim** and **0 double executions**.
4. 10 concurrent `enqueue()` calls with the same `idempotency_key` produce **0 errors**, **1 DB row**, and **9 `deduplicated=True`** responses.
5. Stalled/expired job leases are deterministically recovered without process restart (and non-idempotent jobs move to `INTERRUPTED_NEEDS_REVIEW`).
6. Cancelling a running job prevents a late worker completion from overwriting `CANCELLED`.
7. Parallel `POST /tasks/{id}/approve` calls execute the action **at most once** (second returns `409`); expired or parameter-mutated approvals are rejected.
8. `GET /executions` strictly isolates principals (`alice` never leaks into `local_user`).
9. SSE events survive EventBus/Gateway restart, support `Last-Event-ID` cursor replay without gaps, and return `403` to unauthorized principals even after restart.

### Batch 1 Test Strategy
- **Unit & Schema Migration Tests:** Verify v5 -> v6 additive migration preserves all existing rows and indexes cleanly.
- **Concurrency & Race Tests:** Multi-threaded `claim_next_due_job()`, parallel duplicate `enqueue()`, parallel `decide_approval_sync()`, concurrent SQLite readers + writers.
- **Failure & Restart Recovery Tests:** Simulated crash/restart (re-instantiating `JobQueueManager` and `ExecutionEventBus` against the same SQLite file) verifying job recovery, lease expiry, and SSE `Last-Event-ID` replay.
- **Security / IDOR Tests:** Cross-principal access to `/executions`, `/jobs/{id}/events`, `/runs/{id}/events`, and `/tasks/{id}/approve`, plus tampered approval hash & expired approval checks.
- **Backward-Compatibility Regression Suite:** Full existing `pytest` + `unittest` + `verify_system.py` + `compileall` + `node --check`.
