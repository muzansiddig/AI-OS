# AI-OS Technical Debt Register

Tracked from the M0 architecture audit. Items are prioritized by security and correctness impact.

| Debt ID | Related Finding | Category | Description | Target Milestone |
| --- | --- | --- | --- | --- |
| TD-01 | F-01 | Security | Unauthenticated Gateway & internal service endpoints; no Bearer token or HMAC/shared-secret service auth. | M1 |
| TD-02 | F-02, D-08 | Routing / Security | Unsafe default fallback to `open_interpreter`; brittle regex classifier; broken Arabic morphology; unused confidence score; no approval gate for high-risk actions. | M1 |
| TD-03 | F-04, D-04 | Data / Security | Process-global `SessionMemory`, `ExecutionContext`, `ArtifactManager`; cross-session leakage; no persistence, TTL, retention limits, or trust boundary on memory. | M2 |
| TD-04 | F-05, D-01 | Execution Security | Unrestricted host code execution in `open-interpreter` (`auto_run=True`, global singleton, `os.chdir`) and arbitrary workspace path creation across services. | M3 |
| TD-05 | D-02 | Execution Security | Unvalidated URLs in `browser-use` enabling SSRF to localhost, private CIDRs, cloud metadata (`169.254.169.254`), and `file://` schemes. | M3 |
| TD-06 | F-03, D-03 | Execution Security | Self-improvement engine relies on executable deny-list (bypassed by `python -c`), runs tests before protected-path checks, lacks isolated staging/rollback, lacks concurrency lock, misses untracked/ignored modifications. | M3 |
| TD-07 | F-07, D-06 | Reliability | HTTP 200 returned on failures; stack traces leaked via `traceback.format_exc()`; no correlation IDs, structured logs, rate limits, request size limits, timeouts, or pooled HTTP clients. | M4 |
| TD-08 | F-05, F-06 | Concurrency / Adapters | No per-agent concurrency semaphores; misleading `crewai` (single-agent) and `autogpt` (single `/api/generate` call) adapters; inconsistent service health/capability/execution contracts. | M4 / M5 |
| TD-09 | D-07 | Orchestration | No structured multi-step task planner, execution state machine (`PENDING` -> `PLANNING` -> `READY` -> `RUNNING` -> `WAITING_FOR_APPROVAL` -> `VERIFYING` -> `COMPLETED`/`FAILED`/`CANCELLED`), tool registry, or verification stage. | M6 |
| TD-10 | F-08, F-11 | Hygiene | 25+ empty/dead/duplicated files across `gateway/` and `services/`; committed output artifact with local host path; inaccurate `README.md`. | M4 / M5 |
| TD-11 | F-10 | Dependencies | `pyproject.toml` version pins conflict with installed Python 3.12 stack; missing `python-dotenv` in `services/openhands/pyproject.toml`. | M4 / M8 |
| TD-12 | README gap | Frontend / UX | No frontend exists; need a clean, zero-dependency-bloat local Web UI served by the Gateway (or static HTML/JS/CSS) wired strictly to genuine backend APIs for chat, sessions, tasks, approvals, agents, artifacts, and memory. | M7 |
| TD-13 | F-09 | QA & CI | Minimal test coverage (2 test files); no security regression suite; no GitHub Actions CI workflow. | M8 |
| TD-14 | Hardware | Performance | No inference concurrency cap (16 GB RAM / 2 GB VRAM MX450), no token/context budgets, no latency/memory measurement harness. | M9 |
