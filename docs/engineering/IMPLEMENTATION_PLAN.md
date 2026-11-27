# AI-OS V2 Implementation Plan

This document is the source of truth for transforming AI-OS incrementally from an experimental prototype into a secure, reliable, local-first AI agent platform.

## Architectural Direction

- **Storage:** Single lightweight **SQLite** database (`workspace/data/ai_os.db`, WAL mode) for sessions, messages, persistent user memory (opt-in), tasks/plans/steps, approval tokens, artifacts, and security audit logs. Avoids PostgreSQL/Redis operational overhead on a 16 GB Windows workstation.
- **Authentication:** Local-first API key / Bearer token auth for client-to-Gateway (`AI_OS_API_KEY`, auto-generated into a restricted local secret file or env var when configured, never hardcoded) plus dedicated internal service token (`AI_OS_INTERNAL_TOKEN`, HMAC/constant-time comparison) for Gateway-to-Service calls, and owner-scoped sessions (`owner_id` derived from authenticated principal, independent of client-supplied `session_id`).
- **Execution Security:** Strict separation of Intent Classification -> Policy Validation -> Execution Approval -> Sandboxed Execution. On Windows without guaranteed container/OS-sandbox availability, unrestricted host code execution (`open_interpreter` `auto_run=True`) is **disabled by default** and replaced by a bounded, workspace-jailed subprocess runner (restricted env, allowlisted read-only/workspace commands or safe Python AST/isolated execution with timeout & output cap) unless explicit OS container isolation is verified.
- **Orchestration:** Real finite state machine (`PENDING`, `PLANNING`, `READY`, `RUNNING`, `WAITING_FOR_APPROVAL`, `VERIFYING`, `COMPLETED`, `FAILED`, `CANCELLED`), structured `ToolRegistry`, direct conversation handler (bypassing execution agents via Ollama or safe local responder), multi-step DAG planner with dependencies, parallel execution for independent tasks, approval pause/resume, cancellation, and result verification.
- **Honest Agent Services:**
  - `open_interpreter` -> isolated per-request subprocess execution (no global singleton, no `os.chdir`, disabled unrestricted mode by default).
  - `browser_use` -> SSRF/URL/redirect/scheme validator + safe content framing (browser content marked untrusted).
  - `openhands` -> workspace jail enforcement + bounded iterations + safe error handling (no `TerminalTool` without explicit approval/sandbox).
  - `crewai` -> genuine multi-role structured pipeline (Researcher -> Analyst -> Reviewer) with structured artifact handoffs (or honest fallback when `crewai` SDK unavailable, clearly reporting mode/capabilities).
  - `autogpt` -> renamed/documented accurately as a bounded multi-step goal-execution loop (`goal_runner` / `autogpt` alias) with explicit step budget, tool calls via validated allowlist, and verifiable step progress.
- **Frontend:** Lightweight local Web Console served directly from the Gateway (`/ui` + static assets, no brittle Node build pipeline required at runtime, zero fake data) connected to real Gateway endpoints for Chat, Sessions, Task Timeline (Planning/Approval/Execution/Verification/Result), Approvals (Approve/Reject), Cancellation, Agent Health/Capabilities, Artifacts, and Memory Management.

---

## Milestone Plan

### M0 — Repository Discovery & Baseline (Current)
- **Scope:** Read-only recursive audit, hardware/environment verification, verify F-01..F-11, produce audit & control docs.
- **Acceptance Criteria:** `ARCHITECTURE_AUDIT.md`, `TECHNICAL_DEBT.md`, `IMPLEMENTATION_PLAN.md`, `PROGRESS.md`, `DECISIONS.md`, `TEST_RESULTS.md` committed in `docs/engineering/`.

### M1 — Safe Routing & Authentication
- **Scope:**
  - Replace regex classifier with safe multilingual (English + Arabic) `IntentEngine` separating `general_conversation`, `research`, `coding`, `browser_automation`, `data_analysis`, `file_operations`, `multi_step_task`, `multi_agent_workflow`, `ambiguous`, and `unknown`.
  - Guarantee ordinary conversation, ambiguous, and unknown intents **never** invoke execution agents (`open_interpreter` fallback removed completely).
  - Confidence thresholds drive action: high-confidence safe route, medium/low-confidence clarification request, destructive/privileged actions require explicit approval (`WAITING_FOR_APPROVAL`).
  - Implement local Bearer token authentication (`X-API-Key` / `Authorization: Bearer`), internal service shared-secret header (`X-AI-OS-Internal-Token`), endpoint access policies, session ownership enforcement, request size limits, and token-bucket rate limiting.
  - Create labelled EN + AR + adversarial routing evaluation dataset and automated test suite.
- **Acceptance Criteria:** Routing accuracy >= 95% on EN/AR/adversarial dataset; 0% unsafe execution of ordinary/unknown prompts; unauthenticated requests to protected endpoints return `401`; cross-owner session access returns `403`.

### M2 — Session Isolation & Memory Architecture
- **Scope:**
  - Replace global `SessionMemory`, `ExecutionContext`, and `ArtifactManager` with SQLite-backed `StorageManager` (`sessions`, `messages`, `user_memory`, `artifacts`, `audit_logs`).
  - Enforce request-scoped `RequestContext`, owner-verified session-scoped memory, opt-in persistent user memory, configurable retention/TTL, context size budgets, safe deletion, and untrusted-memory framing (retrieved memory cannot grant tool permissions).
- **Acceptance Criteria:** Cross-session and cross-owner reads/deletes are impossible; concurrent requests have zero state bleed; TTL expiration and context truncation verified by tests.

### M3 — Execution Security & Self-Improvement Hardening
- **Scope:**
  - Implement layered security module: `ToolPolicyEngine`, `ApprovalManager`, `WorkspaceJail` (canonical path validation blocking traversal/symlinks), `URLSecurityValidator` (blocking localhost, RFC1918, loopback, IPv6 link-local/ULA, cloud metadata `169.254.169.254`, non-HTTP(S) schemes, DNS rebinding/redirects).
  - Harden `SelfImprovementEngine`: strict allowlist of test runners (no `python -c`), isolated staging worktree/copy when git is available, filesystem snapshot diffing beyond tracked Git files (detects `.git`, hooks, `.env`, ignored files), protected-path verification *before* running tests, concurrent-job lock, execution timeout, structured audit log, and automatic rollback on violation or failure.
  - Disable unrestricted host code execution by default; enforce explicit OS-sandbox capability verification before allowing privileged execution.
- **Acceptance Criteria:** Security tests prove SSRF blocking, workspace escape blocking, `python -c` rejection, protected-path detection *before* test execution, rollback on violation, and concurrent job lock rejection.

### M4 — API Reliability, Concurrency & Repository Hygiene
- **Scope:**
  - Standardized error envelope (`ErrorResponse`) with proper HTTP status codes (`400`, `401`, `403`, `404`, `409`, `413`, `422`, `429`, `500`, `502`, `503`, `504`); zero stack-trace leakage to clients.
  - Correlation IDs (`X-Request-ID`), structured JSON logging, pooled `httpx.AsyncClient`, configurable timeouts, graceful FastAPI lifespan shutdown, `/health` (liveness) and `/ready` (readiness).
  - Per-agent concurrency semaphores and backpressure.
  - Clean up dead 0-byte placeholders, misplaced duplicate `gateway/` directories inside `services/`, committed runtime output files, and fix `pyproject.toml` dependency compatibility.
- **Acceptance Criteria:** Zero traceback leaks; correct HTTP error status codes; correlation IDs propagated; dead/duplicated files removed and documented.

### M5 — Agent Service Audit & Stabilization
- **Scope:**
  - Standardize all 5 agent services (`open-interpreter`, `browser-use`, `openhands`, `crewai`, `autogpt`) on a shared contract: internal auth verification, `/health`, `/capabilities`, `/chat`, `/cancel` (where supported), workspace jailing, concurrency locks, no traceback leaks, proper HTTP status codes.
  - Eliminate global singleton & `os.chdir` in `open-interpreter`; default to restricted sandboxed execution mode.
  - Add SSRF validator & untrusted-content marking in `browser-use`; fix substring failure bug.
  - Restrict `openhands` workspace & gate `TerminalTool` behind explicit approval/sandbox flag.
  - Upgrade `crewai` to genuine multi-role structured collaboration (Researcher -> Planner/Analyst -> Reviewer) with accurate capability reporting.
  - Upgrade `autogpt` to a bounded autonomous goal-execution loop (plan -> bounded step execution with allowlisted safe tools -> verification -> stop condition) with honest naming/metadata.
- **Acceptance Criteria:** Every service passes contract, auth, error-handling, and capability-honesty tests without requiring external paid APIs.

### M6 — Genuine Orchestration Engine
- **Scope:**
  - Structured `ToolRegistry` (ID, schema, risk level, required permissions, timeout, availability, error behavior; rejects unknown tools & invalid args).
  - Structured `TaskPlanner` (decomposes complex tasks into DAG of `PlanStep` objects with dependencies, budgets, verification criteria, risk level; bypasses planning for simple conversation).
  - `Orchestrator` state machine (`PENDING` -> `PLANNING` -> `READY` -> `RUNNING` -> `WAITING_FOR_APPROVAL` -> `VERIFYING` -> `COMPLETED`/`FAILED`/`CANCELLED`) persisted in SQLite.
  - Support sequential + parallel independent steps, structured artifact handoffs, idempotent-only retries, cancellation, timeouts, approval resume endpoint (`POST /tasks/{id}/approve`, `POST /tasks/{id}/cancel`, `GET /tasks/{id}`).
  - Multi-agent collaboration workflow (Research -> Plan -> Implement/Analyze -> Verify/Review) exchanging structured `StepArtifact` payloads.
- **Acceptance Criteria:** Multi-step dependent & parallel DAG tasks execute, pause on high-risk steps for approval, resume or cancel cleanly, persist state in SQLite, and validate outputs.

### M7 — Frontend Integration & Usability
- **Scope:**
  - Build a clean, responsive local Web Console (`gateway/app/static/`) served at `/` and `/ui` using genuine Gateway APIs (no mocked/hardcoded responses).
  - Supports: Auth token entry, Chat, Session management (create/switch/delete), Task History & Live Status badges (Planning / Waiting for Approval / Running / Verifying / Completed / Failed / Cancelled), Approval Approve/Reject buttons, Cancel Task, Agent Availability & Capabilities panel, Artifacts viewer, and Memory viewer/clearer.
- **Acceptance Criteria:** All UI endpoints return real backend data; UI assets load cleanly; automated tests verify every API route backing the UI.

### M8 — Automated Testing & CI
- **Scope:**
  - Comprehensive `pytest` suites: unit, integration, security regression (all 12 required exploit scenarios), and E2E workflow tests (explicitly distinguishing real local execution vs. mocked external/SDK adapters).
  - Add `.github/workflows/ci.yml` running formatting/lint checks, unit, integration, and security test suites.
- **Acceptance Criteria:** Full test suite passes deterministically; CI workflow valid and complete.

### M9 — Performance, Resource Efficiency & Final Release Verification
- **Scope:**
  - Bounded inference concurrency (default `MAX_INFERENCE_CONCURRENCY=1` for 16 GB RAM / 2 GB VRAM), context/output token budgets, memory cleanup, backpressure.
  - Reproducible benchmark script measuring RAM usage, routing/orchestrator latency, DB throughput, and concurrency behavior (with honest note on Ollama inference if offline in sandbox).
  - Final delivery report with honest Release Gate classification (Level 1–5) and accurate `README.md` / Windows setup instructions.
