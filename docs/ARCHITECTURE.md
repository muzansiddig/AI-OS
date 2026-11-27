# AI-OS Architecture (Implemented State — Schema v7)

This document reflects the **implemented** architecture of AI-OS as of Batch 1.

## 1. System Topology

```mermaid
flowchart TB
    Client["Client / Web Console (/ui)"] -->|"Bearer / X-API-Key"| MW["StreamingBodyLimit + RequestContext Middleware"]
    MW --> API["FastAPI Gateway (56 App Routes)"]

    API -->|"POST /chat"| Orch["Orchestrator (Sync + Async State Machine)"]
    API -->|"POST /chat/async & POST /jobs"| JQ["JobQueueManager (Atomic BEGIN IMMEDIATE + Leases)"]
    API -->|"POST /agency/run"| Agency["AgencyManager (14 Specialists)"]
    API -->|"GET /jobs/{id}/events & /runs/{id}/events"| Bus["Durable ExecutionEventBus (SQLite + SSE + Last-Event-ID)"]

    JQ -->|"enqueue_scopes ∩ live_scopes"| Orch
    JQ --> Bus
    Orch --> Intent["IntentEngine (EN/AR Deterministic Classifier)"]
    Orch --> Planner["TaskPlanner (Validated DAG)"]
    Orch --> Policy["PolicyEngine + Action-Bound Expiring Approvals"]
    Orch --> Disp["Dispatcher (Owner-Propagated + CircuitBreaker)"]
    Disp -->|"HTTP + Internal Token"| Svcs["External Agent Services (8101-8105)"]
    Orch -->|"Direct Chat"| Ollama["Local Ollama (ModelScheduler)"]

    Agency --> Dec["DecisionEngine"]
    Agency --> Ver["VerificationEngine"]
    Agency --> Tools["LocalToolExecutor (15 Jailed Tools)"]
    Agency --> Bus

    Orch --> DB["SQLite WAL (runtime_data/ai_os.db, Schema v6, 6-Conn Pool)"]
    JQ --> DB
    Bus --> DB
    Agency --> DB
    Policy --> DB
```

## 2. Persistence & Concurrency (`gateway/app/storage/database.py`)
- **Database Path:** `runtime_data/ai_os.db` (outside `workspace/`), SQLite **WAL** mode, `busy_timeout = 5000`, `foreign_keys = ON`.
- **Connection Pool:** Bounded 6-connection `queue.Queue` pool with **lock-free concurrent WAL readers** (`connection()`) and explicit **`write_transaction()` (`BEGIN IMMEDIATE` + bounded busy retry)** for atomic mutations. Nested same-thread transactions use SQLite `SAVEPOINT`.
- **Schema v6 Tables:** `schema_migrations`, `sessions`, `session_messages`, `user_memory`, `tasks`, `artifacts`, `audit_logs`, `jobs` (with `idempotency_key`, `scopes_json`, `idempotent`, `worker_id`, `lease_expires_at`), `dead_letter_jobs`, `agent_executions`, `scoped_memory`, `agency_runs`, `decision_records`, `system_state`, `approvals`, `execution_events`.

## 3. Durable Job Lifecycle (`gateway/app/orchestration/job_queue.py`)
```mermaid
stateDiagram-v2
    [*] --> QUEUED: enqueue() [BEGIN IMMEDIATE + IntegrityError dedup]
    QUEUED --> RUNNING: claim_next_due_job() [BEGIN IMMEDIATE + lease_expires_at]
    RETRY_SCHEDULED --> RUNNING: claim_next_due_job()
    RUNNING --> COMPLETED: _finish_job() [WHERE state='RUNNING']
    RUNNING --> WAITING_FOR_APPROVAL: _finish_job() [WHERE state='RUNNING']
    RUNNING --> RETRY_SCHEDULED: _handle_failure() / reclaim_expired_leases()
    RUNNING --> INTERRUPTED_NEEDS_REVIEW: recover/reclaim (idempotent=False)
    RUNNING --> DEAD_LETTER: exhausted attempts or non-retryable
    QUEUED --> CANCELLED: cancel_job()
    RUNNING --> CANCELLED: cancel_job() [cannot be overwritten by late finish]
    RETRY_SCHEDULED --> CANCELLED: cancel_job()
    WAITING_FOR_APPROVAL --> CANCELLED: cancel_job()
```

## 4. Durable Event Streaming (`gateway/app/observability/event_bus.py`)
- Persists canonical events to SQLite `execution_events` with monotonic `seq` IDs.
- Registers live subscriber queue **before** reading historical backlog to eliminate subscribe-gap drops.
- Supports `Last-Event-ID` header and `last_event_id` query parameter cursor replay across reconnects and process restarts.
- Enforces ownership against `jobs`, `agency_runs`, `tasks`, and `execution_events` tables so cross-principal authorization survives restarts.

## 5. DAG Planning, Budgets, Verification, & Async I/O (`task_planner.py`, `orchestrator.py`, `verifier.py`)
- `TaskPlanner.validate_plan()` enforces cycle-free topology, known dependency IDs, no duplicate step IDs, `max_plan_steps`, `max_plan_depth`, registered/available tools, principal capability scopes, and per-step timeout/retry budgets.
- `Orchestrator` shares deduplicated planning, policy, payload, and verification helpers across sync and async execution, enforces `max_concurrent_steps` (`ThreadPoolExecutor` / `asyncio.Semaphore`) and overall `max_task_timeout_seconds`, and invokes `VerificationEngine.verify_step_outcome()` during `VERIFYING` (rejecting empty payloads and non-existent claimed artifacts).
- Async routes (`POST /chat`, `GET /ready`, `POST /tasks/{id}/approve`, `POST /agency/run`, `POST /self-improvement`, `Orchestrator.execute_async`) offload blocking SQLite, policy, and artifact operations via `asyncio.to_thread`.

## 6. Hybrid Intent Classification & Role-Based Model Infrastructure (`intent_engine.py`, `model_scheduler.py`, `config.py`)
- `IntentEngine` runs a 3-stage hybrid pipeline: Stage 1 deterministic EN/AR rules -> Stage 1.5 session-context follow-up carryover (untrusted history, never weakens security) -> Stage 2 optional bounded LLM disambiguation (`AI_OS_HYBRID_INTENT_LLM=true`) strictly for ambiguous/low-confidence prompts, dampening raw LLM confidence (`<= 0.85`) and falling back deterministically on timeout, invalid JSON, or unavailable Ollama.
- `GatewaySettings` and `ModelScheduler` support dynamic reloadable role-based models (`AI_OS_CLASSIFIER_MODEL`, `AI_OS_PLANNER_MODEL`, `AI_OS_AGENT_MODEL`, `AI_OS_SUMMARIZER_MODEL`), Ollama token accounting (`prompt_eval_count`, `eval_count`), error classification, and bounded transient retries (never retrying permanent `4xx` errors).

## 7. Memory Architecture & SQLite FTS5 (`memory/{sanitizer,session,semantic_memory}.py`)
- **Schema v7 (`scoped_memory_fts`):** SQLite FTS5 virtual table + `INSERT`/`UPDATE`/`DELETE` triggers scale lexical BM25 + char-3-gram retrieval beyond 200 items while strictly filtering by `owner_id` and non-expired `expires_at` (honestly lexical retrieval — not vector embeddings).
- **Safety & Hygiene:** `memory/sanitizer.py` scrubs credentials/tokens (`Bearer`, `sk-...`, `ghp_...`, `AKIA...`, PEM keys, `api_key`/`password`) before storage and rejects policy-override/prompt-injection directives from entering persistent memory. Duplicate content across sibling keys is flagged (`duplicate_of`).
- **Context Integration & Retention:** `Orchestrator` injects relevant `scoped_memory` hits inside `untrusted_context.user_memory` (`trusted: False`) when `use_persistent_memory=True`; `JobQueueManager._worker_loop()` runs periodic `db.purge_expired()` sweeps every 60s.

## 8. Dynamic Service Registry & Observability (`services/registry.py`, `core/logger.py`, `observability/metrics.py`)
- `ServiceRegistry` loads from optional validated JSON/YAML (`AI_OS_SERVICES_CONFIG`) or built-in defaults (single source of truth), enforces secret-free configs, supports atomic validate-before-swap reload (`POST /services/reload`), runtime toggle (`POST /services/{name}/toggle`), and live health propagation into `CapabilityRegistry`.
- `core/logger.py` scrubs secrets across both dict keys and nested string/message values; `SlidingWindowRateLimiter` evicts idle buckets under a bounded `max_keys` ceiling; `MetricsRegistry` tracks HTTP, services, retries, cancellations, failure classes, model tokens, event-bus stats, and OpenTelemetry-compatible span exporter hooks.

## 9. Permission-Separated Skills Architecture (`skills/`, `gateway/app/skills/registry.py`)
- Discovers `skills/<name>/SKILL.md` directories with Pydantic-validated frontmatter (`name`, `version`, `description`, `capabilities`, `required_permissions`, `dependencies`, `risk_level`, `origin`).
- Strictly separates skill metadata, untrusted Markdown instructions (`trusted_instructions: False`), declared capabilities, and required execution permissions (enforced independently by `Principal` + `PolicyEngine`).
- Blocks forbidden capabilities/permissions, policy-override instructions, embedded secrets, and missing dependencies; generated skills (`origin: generated`) start inactive/unverified and require explicit `test_passed=True` verification before activation.
