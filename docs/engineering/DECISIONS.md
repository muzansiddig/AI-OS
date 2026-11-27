# AI-OS Architectural Decision Records (ADR)

## ADR-001: SQLite (WAL Mode) Over PostgreSQL + Redis for Local-First Persistence
- **Date:** 2026-11-23
- **Status:** Accepted
- **Context:** Target environment is a single Windows workstation with 15.77 GB RAM (3.67 GB free) and 2 GB VRAM, without guaranteed Docker or WSL2 availability.
- **Decision:** Use Python's built-in `sqlite3` in WAL mode (`workspace/data/ai_os.db`) with explicit schema migrations for sessions, messages, opt-in user memory, tasks/plans/steps, approvals, artifacts, and audit logs.
- **Consequences:** Zero external database daemons, minimal RAM overhead (~5–15 MB), transactional ACID durability, easy backup/recovery. Can be abstracted behind a repository interface if multi-node PostgreSQL is ever required in the future.

## ADR-002: Safe-by-Default Routing & Removal of `open_interpreter` Fallback
- **Date:** 2026-11-23
- **Status:** Accepted
- **Context:** Previous `IntentClassifier` and `Planner` routed all unmatched/general prompts to `open_interpreter` (`auto_run=True`), allowing ordinary chat or prompt injection to trigger host command execution.
- **Decision:** Introduce explicit `general_conversation`, `ambiguous`, and `unknown` intents handled directly by the Gateway's safe conversation responder (local Ollama chat API or safe offline fallback) with zero tool/agent invocation. Require explicit user approval (`WAITING_FOR_APPROVAL`) before any high-risk or destructive action.
- **Consequences:** Eliminates accidental host execution; preserves fast path for simple questions without multi-agent latency.

## ADR-003: Single-User Local Auth + Owner-Scoped Multi-Principal Support
- **Date:** 2026-11-23
- **Status:** Accepted
- **Context:** System needs secure local authentication without bloated user-management infrastructure, while enforcing session ownership independently of client-supplied `session_id` if multiple tokens/principals are configured.
- **Decision:** Authenticate clients via `Authorization: Bearer <token>` or `X-API-Key: <token>` mapped to a principal ID (`owner_id`), supporting single local token (`AI_OS_API_KEY`) or multi-principal map (`AI_OS_API_KEYS=alice:tok1,bob:tok2`). Authenticate Gateway-to-Service calls via `X-AI-OS-Internal-Token` using constant-time `hmac.compare_digest`. Auto-generate ephemeral or persisted restricted-permission local keys if none are supplied in local dev mode — never use hardcoded default secrets.
- **Consequences:** All protected endpoints reject unauthenticated requests (`401`); cross-owner session access returns `403`.

## ADR-004: Honest Execution Sandboxing on Windows
- **Date:** 2026-11-23
- **Status:** Accepted
- **Context:** Application-level Python deny-lists do not provide OS-level sandbox isolation. Docker/WSL2 cannot be assumed available.
- **Decision:** Disable unrestricted host shell/code execution (`open_interpreter` `auto_run=True` and OpenHands `TerminalTool`) by default. Provide a strictly bounded, workspace-jailed subprocess executor for safe allowlisted operations (scrubbed env, timeout, output cap, workspace CWD verification) and require an explicitly verified OS sandbox (`AI_OS_SANDBOX_MODE=docker` with verified runtime, or explicit opt-in acknowledgment) before enabling privileged execution. Never claim an allowlist is an OS sandbox.
- **Consequences:** Prevents arbitrary host compromise while preserving real, verifiable workspace operations.

## ADR-005: Lightweight Local Web Console Served Directly by Gateway
- **Date:** 2026-11-23
- **Status:** Accepted
- **Context:** `README.md` listed `frontend/`, which does not exist in the repository. Adding a heavy Next.js/Vite dev server increases RAM usage on a 16 GB machine already running Qwen3 8B.
- **Decision:** Serve a zero-build-dependency, modern HTML/CSS/vanilla-JS Web Console directly from FastAPI (`/ui` + `/static`), wired 100% to live Gateway REST endpoints.
- **Consequences:** ~0 MB extra RAM overhead, instant startup with the Gateway, zero Node build fragility on Windows, complete visibility into chat, sessions, tasks, approvals, agents, artifacts, and memory.
