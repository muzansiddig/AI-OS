# AI-OS Testing Strategy & Verification Matrix

## 1. Test Suites

| Suite | Command | Scope |
|---|---|---|
| Gateway Unit, Security, Concurrency, & Orchestration | `python -m pytest gateway/tests -v` | Auth, IDOR, workspace jail, SSRF, SQLite v6 WAL concurrency, atomic job claiming/leases, action-bound approvals, contextual ALLOW/ASK/DENY policy, DAG validation/budgets, VerificationEngine, Agency E2E |
| Sandbox Sync Subset *(Windows sandbox without loopback socketpair)* | `python -m pytest gateway/tests --ignore=gateway/tests/test_self_improvement.py -q` | All 103 synchronous tests (excludes 7 `IsolatedAsyncioTestCase` tests in `test_self_improvement.py`) |
| TaskFlow Reference Project | `python -m pytest workspace/projects/run_eceff93a97d1/tests/test_task_app.py -q` | Generated full-stack project regression (8 tests) |
| OpenHands Service Adapter | `python -m unittest discover -s services/openhands/tests -t services/openhands -v` | Workspace containment & bounded iterations (3 tests) |
| Architectural & Static Checks | `python -m compileall -q gateway services scripts && node --check gateway/app/static/app.js && python scripts/verify_system.py` | Bytecode compilation, JS syntax, config/registry/planner invariants |

## 2. Batch Verification Coverage
- **Batch 1 (`gateway/tests/test_batch1_reliability_and_approvals.py` — 8 tests):** Schema v6 WAL concurrent readers/writers, 10-thread atomic `claim_next_due_job()`, 10-thread idempotency `enqueue()`, expired lease reclamation, cancel vs. late-finish guard, Dispatcher owner isolation, 8-thread double-approve race + expiry + tamper rejection, durable EventBus restart & `Last-Event-ID` replay, `/chat/async` & `/jobs/{id}/events` owner isolation.
- **Batch 2 (`gateway/tests/test_batch2_policy_dag_and_verification.py` — 6 tests):** Contextual `ALLOW`/`ASK`/`DENY` rules + deny-by-default, `Orchestrator` contextual policy integration, DAG cycle/depth/size/scope/budget validation, `VerificationEngine.verify_step_outcome()` empty & hallucinated-artifact rejection, `max_concurrent_steps` cap & overall task timeout budget, and `asyncio.to_thread` offload verification.
- **Batch 3 (`gateway/tests/test_batch3_intent_and_models.py` — 5 tests):** Role-based model config & live `settings.reload()`, `ModelScheduler` token telemetry & bounded transient retries (zero retries on permanent 400), EN/AR session-context follow-ups in `IntentEngine` + `Orchestrator`, hybrid LLM disambiguation with confidence dampening & deterministic fallback, and EN/AR evaluation suite (`Accuracy=100%`, `Precision=1.0`, `Recall=1.0`, `F1=1.0`, `False Tool Exec=0`).
- **Batch 4 (`gateway/tests/test_batch4_memory_and_fts5.py` — 3 tests):** Credential/secret scrubbing & policy-override rejection in `user_memory` and `scoped_memory`, duplicate detection, SQLite FTS5 retrieval across 251 items with strict cross-owner isolation + Arabic search + delete/TTL FTS5 sync, and `Orchestrator` untrusted scoped-memory injection + full owner memory clearing.
- **Batch 5 (`gateway/tests/test_batch5_registry_and_observability.py` — 4 tests):** Dynamic `ServiceRegistry` JSON loading, atomic rejection of invalid URLs/schemas/embedded secrets, enable/disable toggle, live health propagation into `CapabilityRegistry`, value/message-level log secret scrubbing, rate-limiter bucket eviction & `max_keys` ceiling, and JSON/Prometheus retry/cancel/failure/token/OTel-span metrics.
- **Batch 6 (`gateway/tests/test_batch6_skills_architecture.py` — 5 tests):** Built-in `SKILL.md` discovery & `CapabilityRegistry` exposure, rejection of privileged/prompt-injection/secret-leaking/missing-dep skills, generated skill non-auto-activation & `test_passed=True` gate, principal scope + `PolicyEngine` DENY enforcement, and Gateway `/skills` route contracts.
