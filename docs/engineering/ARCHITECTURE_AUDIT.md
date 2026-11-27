# AI-OS Architecture Audit (M0 Baseline)

**Audit Date:** 2026-11-23  
**Workspace:** `c:\Users\muzan\Downloads\AI-OS-main`  
**Git Status:** Not a Git repository (`fatal: not a git repository` — extracted source archive; no `.git` metadata, no branch/commit history).

---

## 1. Environment & Hardware Verification

| Component | Observed Value | Operational Impact |
| --- | --- | --- |
| OS | Windows | Native Windows paths, PowerShell execution policy restricts `.ps1` shims (`npm.cmd` works). |
| Total / Available RAM | 15.77 GB / 3.67 GB available | Strict concurrency limits (1 active LLM call) and small context windows required to prevent OOM/paging. |
| GPU | NVIDIA GeForce MX450 (2048 MiB VRAM) | Qwen3 8B (~5.2 GB quantized) cannot fit purely in VRAM; inference runs predominantly on CPU/system RAM with partial offload. |
| Python | 3.12.10 (`fastapi 0.115.0`, `pydantic 2.9.2`, `httpx 0.27.2`, `uvicorn 0.30.6`, `pytest 8.3.3`) | Core gateway/test packages installed globally; heavy optional agent SDKs (`openhands-sdk`, `open-interpreter`, `crewai`, `browser-use`) are not installed in the active environment. |
| Node.js | v24.20.0 (`npm.cmd` available) | Available if needed; no frontend directory currently exists in the repository. |
| Ollama CLI | 0.40.2 | Installed on host; live daemon unreachable inside sandboxed network environment. |
| Docker / WSL2 | Docker CLI 29.8.2; WSL access denied in sandbox | Must NOT be a mandatory runtime dependency. |

---

## 2. Actual System Architecture (As-Implemented Baseline)

```mermaid
flowchart TD
    Client["HTTP Client (Unauthenticated)"]
    GW["Gateway FastAPI (:8000)<br/>gateway/app/main.py"]
    Sup["Supervisor<br/>gateway/app/supervisor/supervisor.py"]
    Plan["Planner<br/>gateway/app/supervisor/planner.py"]
    Cls["IntentClassifier (Regex)<br/>gateway/app/supervisor/classifier.py"]
    Reg["ServiceRegistry<br/>gateway/app/services/registry.py"]
    Disp["Dispatcher & HTTP Client<br/>gateway/app/services/dispatcher.py + client.py"]
    SI["SelfImprovementEngine<br/>gateway/app/services/self_improvement.py"]
    Mem["Global SessionMemory<br/>gateway/app/memory/session.py"]
    Ctx["Global ExecutionContext<br/>gateway/app/supervisor/context.py"]
    Art["Global ArtifactManager<br/>gateway/app/artifacts/manager.py"]

    OI["open-interpreter (:8101)<br/>Global interpreter singleton + auto_run=True"]
    BU["browser-use (:8102)<br/>Unrestricted browser_use.Agent"]
    OH["openhands (:8103)<br/>FileEditorTool + TerminalTool"]
    CR["crewai (:8104)<br/>Single Agent Crew (allow_delegation=False)"]
    AG["autogpt (:8105)<br/>Single Ollama /api/generate call"]
    Ollama["Ollama (:11434)"]

    Client -->|"POST /chat, GET/DELETE /memory,<br/>GET /artifacts, POST /self-improvement"| GW
    GW --> Sup
    GW --> SI
    GW --> Mem
    GW --> Art
    Sup --> Mem
    Sup --> Ctx
    Sup --> Art
    Sup --> Plan
    Plan --> Cls
    Plan --> Reg
    Sup --> Disp
    SI -->|"OpenHandsRunner"| Disp
    SI -->|"subprocess.run(shell=False)"| LocalTests["Host Test Commands"]
    Disp --> OI
    Disp --> BU
    Disp --> OH
    Disp --> CR
    Disp --> AG
    CR -->|"Hardcoded unauthenticated HTTP POST"| BU
    OI --> Ollama
    BU --> Ollama
    OH --> Ollama
    CR --> Ollama
    AG --> Ollama
```

---

## 3. Component & Endpoint Traceability Matrix

| Feature / Endpoint | Implementation File | Reachable? | Actually Works? | Tests? | Dependencies Available? |
| --- | --- | --- | --- | --- | --- |
| `GET /health` | `gateway/app/main.py` | Yes | Yes | No | Yes |
| `GET /services` | `gateway/app/main.py` | Yes | Yes | No | Yes |
| `GET /services/health` | `gateway/app/main.py` | Yes | Partial (sequential awaits, no auth) | No | Yes |
| `POST /chat` | `gateway/app/main.py` -> `Supervisor` | Yes | Broken security & routing (defaults unknown to `open_interpreter`, leaks global state) | No | Depends on services |
| `POST /self-improvement` | `gateway/app/main.py` -> `SelfImprovementEngine` | Yes | Blocked in non-git archive; flawed guardrail ordering (tests run before path check); no lock/rollback | Yes (`gateway/tests/test_self_improvement.py`) | Requires git + OpenHands |
| `GET /memory`, `DELETE /memory` | `gateway/app/main.py` -> `SessionMemory` | Yes | Unsafe (process-global unauthenticated list) | No | Yes |
| `GET /workspace`, `GET /artifacts` | `gateway/app/main.py` | Yes | Unsafe (unauthenticated, process-global list) | No | Yes |
| Open Interpreter Service | `services/open-interpreter/app/` | Separate app | Dangerous (`auto_run=True`, process-wide `os.chdir`, shared state, leaks tracebacks) | No | `open-interpreter` not installed |
| Browser Use Service | `services/browser-use/app/` | Separate app | Unsafe (no SSRF/URL controls, substring failure check, leaks tracebacks) | No | `browser-use` not installed |
| OpenHands Service | `services/openhands/app/` | Separate app | Unsafe (unrestricted workspace path, `TerminalTool` enabled outside assisted mode, leaks tracebacks) | Yes (`services/openhands/tests/test_adapter.py`, fails import without SDK) | `openhands-sdk` not installed |
| CrewAI Service | `services/crewai/app/` | Separate app | Misleading (1 agent, `allow_delegation=False`, hardcoded HTTP call to `:8102`) | No | `crewai` not installed |
| AutoGPT Service | `services/autogpt/app/` | Separate app | Misleading (single Ollama `/api/generate` prompt, no tools/loop) | No | Yes (`httpx` only) |
| Frontend (`frontend/`) | Claimed in `README.md` | **No** | Does not exist | No | N/A |
| `docker-compose.yml` | Root `docker-compose.yml` | No | 0-byte empty file | No | N/A |

---

## 4. Verification of Previous Audit Findings (F-01 through F-11)

| ID | Finding | Status | Concrete Evidence |
| --- | --- | --- | --- |
| **F-01** | Authentication | **CONFIRMED** | Zero auth middleware or token verification in `gateway/app/main.py` or any service `app/main.py`. `/memory`, `/artifacts`, `/chat`, `/self-improvement`, and service `/chat` endpoints are completely open. |
| **F-02** | Unsafe routing fallback | **CONFIRMED** | `gateway/app/supervisor/classifier.py:82-86` returns `suggested_services=["open_interpreter"]` for `general_task`. `gateway/app/supervisor/planner.py:23-24` unconditionally appends `"open_interpreter"` if no service matched. Ordinary conversation ("Hello", "What is 2+2?") routes straight to a host-executing terminal agent. |
| **F-03** | Self-improvement guardrails | **CONFIRMED** | `gateway/app/services/self_improvement.py:153-160` executes arbitrary test commands *before* validating whether protected paths (`.git`, `.env`, `.github/workflows`, `.ssh`, `.aws`) were modified; relies on executable deny-list (`DENIED_EXECUTABLES`, bypassed via `python -c ...`); does not detect ignored/non-git filesystem modifications; lacks concurrency locking and rollback. |
| **F-04** | Session and memory isolation | **CONFIRMED** | `gateway/app/memory/session.py`, `gateway/app/supervisor/context.py`, and `gateway/app/artifacts/manager.py` are process-global singletons mutated by every `Supervisor.execute()` call. `session_id` is stored inside message dicts but never used to partition reads, writes, context, or artifacts. |
| **F-05** | Shared interpreter state | **CONFIRMED** | `services/open-interpreter/app/adapter.py:51-61` executes `os.chdir(execution_workspace)` (process-wide CWD mutation across threads) and invokes the process-global `interpreter` singleton with `interpreter.auto_run = True`, sharing state/history across all callers. |
| **F-06** | Misleading agent capabilities | **CONFIRMED** | `services/autogpt/app/adapter.py:29-63` is a single Ollama `/api/generate` call; `services/crewai/app/adapter.py:38-73` runs 1 agent with `allow_delegation=False`; `services/browser-use/app/adapter.py:57-61` marks any response containing the substring `"error"` or `"invalid"` as failed. |
| **F-07** | HTTP error handling | **CONFIRMED** | All 5 services catch `Exception` inside `adapter.chat()` and return HTTP `200` with `{"success": False, "detail": traceback.format_exc()}`. Global exception handlers also return raw `str(exc)` without correlation IDs. |
| **F-08** | Dead and duplicated files | **CONFIRMED** | 0-byte files: `docker-compose.yml`, `gateway/adapters/*.py` (5 files), `gateway/agents/*.py` (2 files), `gateway/app/models.py`, `gateway/app/core/config.py`, `gateway/app/core/logger.py`, `gateway/app/routers/ai_router.py`, `gateway/app/routers/health.py`, `services/open-interpreter/app/routes.py`, `services/*/README.md`, `services/*/app/config.py`. Misplaced duplicates: `services/browser-use/gateway/**`, `services/browser-use/app/services/browser-use/**`, `services/browser-use/app/supervisor/**`, `services/open-interpreter/gateway/**`, `gateway/app/router.py`, `gateway/app/services/classifier.py` (duplicate classifier), `gateway/app/adapter.py` (broken undefined `interpreter`). |
| **F-09** | Test coverage and CI | **CONFIRMED** | No `.github/workflows/` directory. Only 2 unittest files exist (`gateway/tests/test_self_improvement.py` and `services/openhands/tests/test_adapter.py`). Zero tests for routing, auth, memory isolation, concurrency, SSRF, or API contracts. |
| **F-10** | Dependencies | **CONFIRMED** | `pyproject.toml` files pin `fastapi>=0.141.1`, `uvicorn>=0.52.1`, `pydantic>=2.13.4` (unrealistic/mismatched with local Python 3.12 environment's `fastapi 0.115.0`, `uvicorn 0.30.6`, `pydantic 2.9.2`), and `services/openhands/pyproject.toml` omits `python-dotenv` even though `adapter.py` imports `dotenv`. |
| **F-11** | Repository hygiene | **CONFIRMED** | Runtime artifact committed at `services/open-interpreter/outputs/open_interpreter_last.txt` containing local host path `C:\Users\muzan\AI-OS\workspace\temp`. `README.md` documents nonexistent `frontend/`, `docker/`, `memory/`, `models/` directories. |

---

## 5. Additional Defects Discovered

| ID | Defect | Severity | Location |
| --- | --- | --- | --- |
| **D-01** | **Arbitrary Workspace Path Traversal** | Critical | `services/open-interpreter/app/adapter.py:25-32`, `services/openhands/app/adapter.py:45-46`, `services/autogpt/app/adapter.py:25-26` accept any client-supplied `workspace` path and call `mkdir(parents=True)` on arbitrary host directories. |
| **D-02** | **SSRF & Unvalidated Browser URLs** | Critical | `services/browser-use/app/adapter.py:47` sets `directly_open_url=True` with zero validation against `localhost`, `127.0.0.0/8`, private RFC1918 CIDRs, link-local (`169.254.169.254`), `file://`, or redirects. |
| **D-03** | **Command Execution Bypass in Self-Improvement** | High | `SelfImprovementEngine._validate_commands` uses an executable deny-list (`DENIED_EXECUTABLES`) while allowing `python -c "..."`, which trivially executes arbitrary shell/network/git commands. |
| **D-04** | **Prompt Injection via Context/Memory** | High | `Supervisor.execute()` merges untrusted `request_context`, global `context.data`, and `previous_results` straight into agent payloads with no trust boundary or sanitization. |
| **D-05** | **Broken `verify_system.py` Assertion** | Medium | `scripts/verify_system.py:64` checks `any(s in plan for s in expected_services)` where `plan` is a `dict` (`{"intent": ..., "services": [...]}`), so it checks dict keys instead of `plan["services"]` — and `verify_all_services.py:118` expects `general_task` for `autogpt` while classifier returns `autonomous_task`. |
| **D-06** | **No Request Size Limits, Rate Limiting, or Correlation IDs** | Medium | `gateway/app/main.py` has no body size cap, no rate limiter, no `X-Request-ID`, no structured logging, and no graceful shutdown / client pooling (`httpx.AsyncClient` instantiated fresh on every call). |
| **D-07** | **No Task State Machine or Persistence** | Medium | Every request is synchronous in-memory; no SQLite persistence for sessions, tasks, approvals, audit logs, or artifacts. |
| **D-08** | **Arabic Routing Word-Boundary Bug** | Medium | `gateway/app/supervisor/classifier.py:19` uses `\b` regex word boundaries, which break on Arabic prefixes/conjunctions (e.g., `وافتح`, `لتشغيل`, `بملف`) and lacks Arabic intent coverage for conversation, research, coding, and browsing. |
