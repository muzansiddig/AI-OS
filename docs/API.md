# AI-OS Gateway API Reference (Batch 1 Contracts)

All protected endpoints require `Authorization: Bearer <token>` or `X-API-Key: <token>`. Responses include `X-Request-ID` and `X-Trace-ID` headers.

## 1. Synchronous & Asynchronous Chat / Jobs

### `POST /chat` *(Scope: `chat` — Preserved Backward-Compatible)*
Executes synchronously through `Orchestrator`.
- **Request:** `{ "prompt": str, "session_id"?: str, "context"?: dict, "use_persistent_memory"?: bool }`
- **Response (`200 OK`, `ChatResponse`):** Includes `request_id`, `task_id`, `session_id`, `state`, `intent`, `action`, `confidence`, `risk_level`, `requires_approval`, optional `approval_id`, optional `approval_expires_at`, `plan`, `steps`, `results`, `response`, `artifacts`.

### `POST /chat/async` *(Scope: `chat` — New in Batch 1)*
Asynchronous companion to `POST /chat`. Enqueues a durable SQLite job preserving the caller's exact scopes.
- **Request (`JobCreateRequest`):**
  ```json
  {
    "prompt": "Analyze workspace report",
    "session_id": "sess_optional",
    "context": {},
    "max_attempts": 3,
    "idempotency_key": "optional-client-key",
    "idempotent": true,
    "use_persistent_memory": false
  }
  ```
- **Response (`202 Accepted`):** Durable job record including `job_id`, `state`, `deduplicated`, `idempotent`, `scopes`, `trace_id`.

### `POST /jobs` *(Scope: `tasks` — Backward-Compatible + `idempotent` & `use_persistent_memory`)*
Same request/response schema as `POST /chat/async`.

### `GET /jobs`, `GET /jobs/{job_id}`, `GET /jobs/dlq`, `POST /jobs/{job_id}/cancel` *(Scope: `tasks`)*
Owner-isolated job inspection, dead-letter queue listing, and atomic cancellation.

## 2. Durable Event History & SSE Streaming

### `GET /jobs/{job_id}/events/history` *(Scope: `tasks` — New in Batch 1)*
Returns durable ordered job lifecycle events (`job_queued`, `job_started`, `job_waiting_approval`, `job_retry_scheduled`, `job_completed`, `job_dead_lettered`, `job_cancelled`, `job_interrupted`).
- **Query:** `last_event_id` (optional event ID or monotonic `seq` integer).
- **Errors:** `403` if job belongs to another principal; `404` if unknown.

### `GET /jobs/{job_id}/events` *(Scope: `tasks` — New in Batch 1)*
Authenticated Server-Sent Events (`text/event-stream`) stream with `: heartbeat` keep-alives.
- **Replay Cursor:** Supports `Last-Event-ID` HTTP header or `last_event_id` query param.

### `GET /runs/{run_id}/events/history` & `GET /runs/{run_id}/events` *(Scope: `tasks`)*
Updated in Batch 1 to persist across restarts, support `Last-Event-ID` cursor replay, and enforce DB-backed ownership (`403` across restarts).

## 3. Approvals & Executions

### `POST /tasks/{task_id}/approve` *(Scope: `approvals`)*
- **Request:** `{ "decision": "approve" | "reject", "note"?: str }`
- **Semantics (Batch 1):** Atomic CAS against durable `approvals` table; returns `409 Conflict` if already consumed, concurrently approved, expired, or parameter-hash invalidated; returns `403` for non-owners.

### `GET /executions` *(Scope: `tasks`)*
Returns `agent_executions` strictly owned by the calling principal (fixed in Batch 1 so non-default principals never leak into `local_user`).

## 4. Dynamic Service Registry & Expanded Metrics (Batch 5)

### `POST /services/{service_name}/toggle` *(Scope: `approvals`)*
Query param `enabled: bool`. Dynamically enables or disables a registered service and audits the change.

### `POST /services/reload` *(Scope: `approvals`)*
Optional query param `config_path` (or `AI_OS_SERVICES_CONFIG`). Validates JSON/YAML schema and enforces zero embedded secrets before atomically swapping registry state (`400` on invalid config without mutating active state).

### `GET /metrics` *(Scope: `services`)*
Supports `format=json` and `format=prometheus`; includes HTTP counters, service timings, job states, `job_retries_total`, `job_cancellations_total`, `failure_classes`, `model_scheduler` token counters, `event_bus` stats, and `spans_recorded`.

## 5. Skills Architecture Endpoints (Batch 6)

### `GET /skills` & `GET /skills/{skill_name}` *(Scope: `services`)*
Lists discovered `SKILL.md` skills (with `active_only` filter and `load_errors`) or returns full skill details (`trusted_instructions: False`).

### `POST /skills/{skill_name}/activate` *(Scope: `approvals`)*
Query params `active: bool = True`, `test_passed: bool = False`. Enforces full schema, instruction, capability, security, dependency, and test gates before activating generated skills (`400` on validation failure).

### `POST /skills/reload` *(Scope: `approvals`)*
Atomically re-discovers and re-validates all `skills/<name>/SKILL.md` directories.
