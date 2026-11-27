# Changelog

## Batch 6 — Permission-Separated Skills Architecture, CI Lint Gates, & Canonical Docs Parity (2026-11-27)

### Skills Architecture (Workstream F)
- **AUD-012 (P3):** Implemented `gateway/app/skills/registry.py` (`SkillRegistry`) with `SKILL.md` frontmatter discovery, strict Pydantic schema validation, separation between instructions (`trusted_instructions: False`) and permissions, forbidden capability/secret/prompt-injection rejection, dependency checks, generated-skill activation gate (`test_passed=True` required), and `PolicyEngine` + `Principal` scope authorization.
- Added reference built-in skills `skills/code-review/SKILL.md` and `skills/workspace-data-audit/SKILL.md`, exposed `/skills`, `/skills/{skill_name}`, `/skills/{skill_name}/activate`, and `/skills/reload` in `gateway/app/main.py`, and surfaced active verified skills in `CapabilityRegistry`.

### Quality Gates & Documentation
- **AUD-017 (P2):** Added `ruff` & `mypy` dev extras and `[tool.ruff]` config to `gateway/pyproject.toml`, and added `ruff check --select E9,F63,F7,F82` to `.github/workflows/ci.yml`.
- **AUD-018 (P3):** Added `gateway/tests/test_batch6_skills_architecture.py` (5 tests) and synchronized all canonical docs (`ENGINEERING_AUDIT.md`, `ARCHITECTURE.md`, `SECURITY.md`, `API.md`, `TESTING.md`, `IMPLEMENTATION_ROADMAP.md`, `CHANGELOG.md`).

## Batch 5 — Dynamic Validated Service Registry & Operational Observability (2026-11-27)

### Service Registry (Workstream G)
- **AUD-010 (P2):** Upgraded `ServiceRegistry` with Pydantic config schema validation (`ServiceRegistryConfigSchema`), optional JSON/YAML single-source loading (`AI_OS_SERVICES_CONFIG`), secret-free config enforcement, atomic validate-before-swap reload (`POST /services/reload`), runtime toggle (`POST /services/{name}/toggle`), and live health tracking (`update_health()`) wired into `GET /services/health`, `Dispatcher`, and `CapabilityRegistry`.

### Observability & Auth Hygiene (Workstream H)
- **AUD-016 (P2):** Upgraded `core/logger.py` to scrub secrets across log messages and nested string/list/dict values.
- Bounded `SlidingWindowRateLimiter` memory in `security/auth.py` with `evict_expired()` and `max_keys=4096`.
- Expanded `MetricsRegistry` (`observability/metrics.py`) with `job_retries_total`, `job_cancellations_total`, `failure_classes`, `model_scheduler` tokens, `event_bus` stats (JSON + Prometheus), and an OpenTelemetry-compatible span exporter hook (`register_span_exporter`, `record_span`).
- Added `gateway/tests/test_batch5_registry_and_observability.py` (4 tests) and updated `docs/ARCHITECTURE.md`, `docs/API.md`, `docs/TESTING.md`, and `docs/IMPLEMENTATION_ROADMAP.md`.

## Batch 4 — Memory Security, SQLite FTS5 Indexing, Retention Purge, & Untrusted Context Injection (2026-11-27)

### Memory Architecture (Workstream E)
- **AUD-011 (P2):** Added `gateway/app/memory/sanitizer.py` to scrub secrets/credentials (`Bearer`, `sk-...`, `ghp_...`, `AKIA...`, PEM keys, key/value secrets) before persistence and reject policy-override / prompt-injection directives in both `user_memory` and `scoped_memory`.
- Added additive SQLite **Schema v7** migration (`scoped_memory_fts` FTS5 virtual table + `INSERT`/`UPDATE`/`DELETE` sync triggers) removing the 200-item search ceiling while preserving strict `owner_id` isolation and honest lexical retrieval disclosure (`sqlite_fts5_bm25_char_ngram`).
- Added duplicate content detection (`duplicate_of`), full owner cleanup in `MemoryManager.clear_owner_memory()`, periodic 60s `db.purge_expired()` sweeps in `JobQueueManager._worker_loop()`, and opt-in untrusted scoped-memory retrieval in `Orchestrator`.
- Added `gateway/tests/test_batch4_memory_and_fts5.py` (3 tests) and updated `docs/ARCHITECTURE.md`, `docs/TESTING.md`, and `docs/IMPLEMENTATION_ROADMAP.md`.

## Batch 3 — Context-Aware Hybrid Intent Engine & Role-Based Model Telemetry (2026-11-27)

### Intent Engine (Workstream B)
- **AUD-008 (P2):** Extended `IntentEngine` with `classify_with_telemetry()`, EN/AR session-context follow-up resolution (`context_carryover`), and optional bounded Stage 2 LLM disambiguation (`AI_OS_HYBRID_INTENT_LLM=true`) strictly for ambiguous/low-confidence prompts.
- Dampened uncalibrated LLM confidence (`<= 0.85`), preserved all policy/security invariants (LLM cannot downgrade risk, clear approval, or invent services), and enforced deterministic fallback on timeout, invalid JSON, or unavailable Ollama.
- Wired `session_history` into `IntentEngine.classify()` in both `Orchestrator.execute_sync` and `execute_async` (offloaded via `asyncio.to_thread`).

### Model Infrastructure (Section 5)
- **AUD-013 (P2):** Added reloadable role-based model config (`AI_OS_CLASSIFIER_MODEL`, `AI_OS_PLANNER_MODEL`, `AI_OS_AGENT_MODEL`, `AI_OS_SUMMARIZER_MODEL`) in `GatewaySettings` and dynamic resolution in `ModelScheduler`.
- Captured Ollama token counts (`prompt_eval_count`, `eval_count`), error classification (`timeout`, `rate_limit`, `unavailable`, `permanent`, `transient_http`), failure rate, and bounded transient retries (zero retries on permanent 4xx errors).

### Tests & Documentation
- Added `gateway/tests/test_batch3_intent_and_models.py` (5 tests including EN/AR Accuracy/Precision/Recall/F1/Latency evaluation harness); updated `docs/ARCHITECTURE.md`, `docs/TESTING.md`, `docs/IMPLEMENTATION_ROADMAP.md`, and `.env.example`.

## Batch 2 — Contextual Policy Engine, DAG Validation & Budgets, Verification Wiring, & Async I/O Offload (2026-11-27)

### Security
- **AUD-007 (P1):** Extended `PolicyEngine` with `PolicyEffect` (`ALLOW` / `ASK` / `DENY`) and `PolicyRule` matching `(owner_id, session_id, service, capability, resource, action, risk_level)`, deny-by-default on unrecognized actions/missing scopes, and explicit `DENY` precedence over `ASK`/`ALLOW` (non-bypassable by approval).

### Orchestration, Verification, & Performance
- **AUD-015 (P2):** Hardened `TaskPlanner.validate_plan()` with duplicate-ID, self-dep, cycle, `max_plan_steps`, `max_plan_depth`, registered/available capability, principal-scope, and per-step timeout/retry budget checks.
- **AUD-015 (P2):** Deduplicated ~305 lines between `Orchestrator.execute_sync` and `execute_async`, enforced `max_concurrent_steps` (`AI_OS_MAX_CONCURRENT_STEPS`) and overall `max_task_timeout_seconds`, and wired `VerificationEngine.verify_step_outcome()` (rejecting empty payloads and missing claimed artifacts).
- **AUD-009 (P1):** Offloaded synchronous SQLite, policy, kill-switch, and artifact I/O in async Gateway endpoints (`/ready`, `/chat`, `/agency/run`, `/tasks/{id}/approve`, `/self-improvement`) and `Orchestrator.execute_async` via `asyncio.to_thread`.

### Tests & Documentation
- Added `gateway/tests/test_batch2_policy_dag_and_verification.py` (6 tests), `docs/TESTING.md`, and `docs/IMPLEMENTATION_ROADMAP.md`; updated `docs/ARCHITECTURE.md` and `docs/SECURITY.md`.

## Batch 1 — Execution Reliability, Ownership Integrity, Atomic Approvals, & Durable Events (2026-11-27)

### Security
- **AUD-001 (P0):** Propagated caller `owner_id`, `task_id`, `job_id`, and `trace_id` from `Orchestrator` into `Dispatcher.dispatch()`; changed omitted-owner fallback to `"system_internal"` so non-default principals never leak into `"local_user"` in `agent_executions`.
- **AUD-002 (P0):** Added durable `approvals` table (Schema v6) with SHA-256 `params_hash` action binding, expiration TTL, frozen-plan execution, and atomic `BEGIN IMMEDIATE` CAS transitions preventing double-approve races, replay, and parameter tampering.
- **AUD-006 (P1):** Enforced DB-backed stream ownership checks in `ExecutionEventBus.verify_access()` so cross-principal SSE/history isolation survives Gateway restarts.
- **AUD-014 (P1):** Removed stale legacy SQLite files (`workspace/data/ai_os.db*`) from inside `workspace/`.

### Reliability & Persistence
- **AUD-003 (P0):** Made `JobQueueManager.claim_next_due_job()` atomic under `BEGIN IMMEDIATE` with `worker_id` & `lease_expires_at`, added automatic expired-lease reclamation (`reclaim_expired_leases()`), and enforced state-guarded transitions so late worker completions cannot overwrite `CANCELLED`.
- **AUD-004 (P1):** Eliminated concurrent `idempotency_key` TOCTOU `IntegrityError` crash in `JobQueueManager.enqueue()`.
- **AUD-005 (P1):** Removed process-wide `_tx_lock` from pooled SQLite readers in `Database.connection()` and added explicit `Database.write_transaction()` (`BEGIN IMMEDIATE` + bounded busy retry) with `isolation_level=None`.
- **AUD-006 (P1):** Persisted `ExecutionEventBus` to SQLite `execution_events` with monotonic `seq`, zero-drop subscribe ordering, `Last-Event-ID` cursor replay, and backpressure drop counters.

### API & Documentation
- Added `POST /chat/async`, `GET /jobs/{job_id}/events`, `GET /jobs/{job_id}/events/history`, `Last-Event-ID` support on `/runs/{run_id}/events`, and `idempotent` / `use_persistent_memory` fields on `JobCreateRequest` while preserving 100% backward compatibility for `POST /chat` and `POST /jobs`.
- Added `docs/ENGINEERING_AUDIT.md`, `docs/ARCHITECTURE.md`, `docs/SECURITY.md`, `docs/API.md`, and `gateway/tests/test_batch1_reliability_and_approvals.py`.
