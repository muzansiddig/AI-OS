# AI-OS Security Architecture (Implemented Controls)

## 1. Authentication & Authorization (`gateway/app/security/auth.py`, `gateway/app/security/policy.py`)
- Constant-time (`hmac.compare_digest`) Bearer / `X-API-Key` authentication supporting multi-principal scoped tokens (`AI_OS_API_KEYS`).
- Ephemeral local key stored outside `workspace/` at `runtime_data/.ephemeral_key` with restricted OS ACLs (`icacls` on Windows / `0600` on POSIX) and unlinked on clean shutdown.
- Background jobs persist caller scopes at enqueue time and execute under the intersection `enqueue_scopes ∩ live_principal_scopes` (revoked principals are rejected with non-retryable failure).
- **Contextual `ALLOW` / `ASK` / `DENY` Policy Engine (`AUD-007`):** Evaluates `(owner_id, session_id, service, capability, resource, action, risk_level)` with deny-by-default on unknown actions or missing scopes, explicit `DENY` precedence (cannot be overridden by `approval_granted`), and `ASK` rules creating action-bound approvals.

## 2. Action-Bound, Expiring, Atomic Approvals (`gateway/app/orchestration/orchestrator.py`)
- High/critical-risk planned actions create an immutable row in SQLite `approvals` containing:
  - `approval_id`, `task_id`, `owner_id`, `session_id`, `action_name`, `capability`, `risk_level`, `expires_at` (default 15 minutes), `plan_json`, and `params_hash` (SHA-256 of canonical owner/session/prompt/steps).
- `POST /tasks/{task_id}/approve` executes inside a single `BEGIN IMMEDIATE` transaction that:
  1. Verifies task & approval ownership (`403` on mismatch).
  2. Rejects expired approvals (`409`, marks approval `expired` and task `CANCELLED`).
  3. Recomputes `params_hash` and rejects any mutated/tampered action or prompt (`409`, marks approval `invalidated`).
  4. Atomically transitions `approvals.status: pending -> consumed` and `tasks.state: WAITING_FOR_APPROVAL -> READY` so concurrent double-approves execute **at most once**.
  5. Executes the frozen `approved_plan` (no silent re-planning) while still enforcing hard `PolicyEngine` checks (SSRF, workspace jail, sandbox gate).

## 3. Tenant & Filesystem Isolation
- **Execution Ownership (`AUD-001`):** `Orchestrator` explicitly propagates `owner_id`, `task_id`, `job_id`, and `trace_id` into `Dispatcher.dispatch()`. Omitted caller IDs default to `"system_internal"` and never leak into `"local_user"`.
- **Event Stream Ownership (`AUD-006`):** `ExecutionEventBus.verify_access()` resolves authoritative ownership from SQLite tables across restarts and rejects unauthorized principals with `403`.
- **Workspace Jail (`gateway/app/security/workspace_jail.py`, `services/common/service_runtime.py`):** Blocks path traversal, protected prefixes (`.git`, `.env`, `.ssh`, `.aws`, `runtime_data`), UNC paths (`\\`, `//`), and cross-platform Windows drive paths on POSIX. Local filesystem tools are partitioned under `workspace/owners/<collision_free_slug>/`.
- **Execution Sandboxing (`gateway/app/security/sandbox.py`):** Unrestricted host shell execution is disabled by default; allowlisted test commands run with `shell=False`, scrubbed environment, output caps, timeouts, and Windows `JobObject` memory/process caps.
- **Emergency Kill Switch:** Persistent SQLite state (`GET/POST /admin/kill-switch`) immediately halts `/chat`, `/chat/async`, `/jobs`, `/agency/run`, `/tools/local/*/execute`, `/tasks/*/approve`, `/self-improvement`, and background job workers.
