---
title: AI-OS
emoji: 🧠
colorFrom: indigo
colorTo: blue
sdk: docker
app_port: 8000
pinned: false
---

# AI-OS — Autonomous Agentic Multi-Agent Agency Platform (Local-First)

AI-OS is a local-first, security-hardened multi-agent orchestration and agency platform built on Python, FastAPI, SQLite (WAL mode), and local Ollama inference.

Instead of asking *"Which agent should I use?"*, the user submits an objective — and AI-OS classifies intent safely, validates security policy, builds a dependency-aware DAG plan across specialist agents, executes real sandboxed tools, runs an independent reviewer-and-correction loop, persists durable state, and delivers verified artifacts.

---

## Feature Verification Status

Every subsystem is labeled strictly according to verified execution evidence:

| Subsystem | Status | Evidence / Notes |
| --- | --- | --- |
| Gateway REST API, Auth, Scopes & Rate Limiting | **IMPLEMENTED AND VERIFIED** | All protected routes verified (`test_routing_and_auth.py`, `test_security_regressions.py`) |
| Multilingual Intent Engine (EN + AR + Adversarial) | **IMPLEMENTED AND VERIFIED** | 51/51 labelled evaluation dataset passed (`0%` unsafe fallback) |
| 14-Specialist Multi-Agent Agency Engine (`POST /agency/run`) | **IMPLEMENTED AND VERIFIED** | Parallel DAG execution, inter-agent artifact handoffs, independent reviewer-and-correction loop, cancellation (`POST /agency/runs/{id}/cancel`), and mid-run checkpoints |
| Unified Intelligence Layer (`/capabilities`, `/decisions`) | **IMPLEMENTED AND VERIFIED** | Unified 34-entity CapabilityRegistry, auditable Hybrid DecisionEngine (SQLite `decision_records`), and standalone 3-tier VerificationEngine |
| Real Local Tool Suite (`POST /tools/local/{tool}/execute`) | **IMPLEMENTED AND VERIFIED** | 15 owner-isolated local tools: file I/O, CSV validation/statistics, SVG charts, allowlisted `pytest`/`unittest`/`py_compile`, Python AST security scanner, workspace SQLite, lexical memory, SSRF-checked fetch, JS syntax & API contract validators |
| Centralized Model Scheduler (`GET /model/scheduler`) | **IMPLEMENTED AND VERIFIED** | Single shared bounded-concurrency queue (`max=1` default for 16 GB RAM / 2 GB VRAM) across direct chat & specialists, with tiered local model support (`fast` / `reasoning`) |
| SQLite WAL Persistence (Schema v10, Pooled) & Backups | **IMPLEMENTED AND VERIFIED** | Stored in `runtime_data/ai_os.db` (outside user `workspace/`): `sessions`, `session_messages`, `tasks`, `task_runs`, `execution_spans`, `jobs`, `dead_letter_jobs`, `agent_executions`, `artifacts`, `audit_logs`, `scoped_memory` (FTS5), `agency_runs`, `decision_records`, `evaluation_records`, `desktop_sessions`, `desktop_permissions`, `desktop_action_steps`, `desktop_action_approvals` |
| Unified Trace Architecture & Safe Web Research (Phases 1–2) | **IMPLEMENTED AND VERIFIED** | Unified `task_id`/`run_id`/`trace_id`/`span_id`, W3C `traceparent`, atomic cancel guard, SSRF/redirect/robots.txt/CAPTCHA-safe bounded web research (`test_trace_architecture.py`, `test_phase2_safe_web_research.py`) |
| Safe Coding Workspace, App Workflow Manager & Scoped Access (Phases 3–4) | **IMPLEMENTED AND VERIFIED** | Isolated staging, unified diff artifacts, allowlisted test runner, approval-gated DAG workflows, granular least-privilege scopes, `NetworkAccessPolicy`, and `ProcessTracker` (`test_phase3_safe_coding_workspace.py`, `test_phase4_workflow_app_manager.py`, `test_hardened_scoped_access.py`) |
| AI & Agent Quality Evaluation (`/evaluations`) | **IMPLEMENTED AND VERIFIED** | Pluggable deterministic + advisory + human-feedback evaluators separating AI quality and Agent quality from technical execution status (`test_ai_and_agent_quality_evaluation.py`) |
| Owner-Delegated Desktop Visual Control & Fast E-Stop (`/desktop/*`) | **IMPLEMENTED AND VERIFIED (MOCK/ISOLATED)** | 18 opt-in DB permissions (disabled by default), CAS E-Stop (`<100ms`), separate sensitive action approvals, Dashboard `Desktop Control` tab + permanent `توقف كل التحكم` button; honest `UnconfiguredDesktopBackend` default when no verified OS GUI library is installed (`test_desktop_visual_control.py`) |
| Durable Async Job Queue, Idempotency, Backoff, DLQ & Crash Recovery | **IMPLEMENTED AND VERIFIED** | Duplicate prevention via `idempotency_key` + deterministic `RUNNING` job recovery across simulated Gateway restart (E2E Test 5) |
| Owner-Isolated Memory & Hybrid Lexical Retrieval | **IMPLEMENTED AND VERIFIED** | Lexical BM25 + character 3-gram retrieval (`lexical_bm25_char_ngram` — **not** neural embeddings) over `project`, `preference`, `task`, and `long_term` namespaces |
| Circuit Breakers, Metrics (`/metrics`) & Trace Spans | **IMPLEMENTED AND VERIFIED** | `CLOSED` → `OPEN` → `HALF_OPEN`, safe capability fallback, JSON & Prometheus exposition |
| Operations Dashboard (`/ui`) & Agency Studio | **IMPLEMENTED BUT NOT VERIFIED** | Static HTML/CSS/JS assets pass `node --check` and route-contract verification; live browser click-through blocked by sandbox loopback restriction |
| Live Ollama `qwen3:8b` Inference & Live Multi-Service HTTP Startup | **BLOCKED BY ENVIRONMENT** | Sandbox blocks loopback TCP (`127.0.0.1:8000`, `11434`, `8101–8105`); run `.\scripts\start_aios.ps1` on native Windows |
| OS Container Sandboxing (Docker) | **NOT IMPLEMENTED** | Unrestricted host shell execution remains **disabled by default**; workspace jail and command allowlists provide application-level containment |

---

## Specialist Agents (`GET /agency/agents`)

AI-OS provides 14 distinct specialist agents with independent execution contexts, explicit tool allowlists, and shared bounded model scheduling:

1. `research_agent` — Market & competitor evidence gathering
2. `technical_research_agent` — Technical feasibility & hardware constraints
3. `product_manager_agent` — Structured PRD & acceptance criteria
4. `requirements_analyst_agent` — Testable functional specs, data constraints, & edge cases
5. `business_analyst_agent` — Pricing comparison & business modeling
6. `software_architect_agent` — Modular architecture, SQLite schema, & API contracts
7. `backend_developer_agent` — Authenticated SQLite CRUD backend coding & defect repair
8. `frontend_developer_agent` — HTML/JS UI implementation
9. `integration_engineer_agent` — Frontend/backend API contract & JS syntax verification
10. `ai_engineer_agent` — Local LLM & inference budget specification
11. `data_analyst_agent` — CSV validation, reproducible statistics, correlations, & SVG visualizations
12. `qa_engineer_agent` — Automated `pytest` authoring & real sandbox test execution
13. `security_reviewer_agent` — Independent Python AST static security scanning & deliverable review
14. `technical_writer_agent` — Consolidated Markdown deliverable report authoring

---

## Windows Installation, Startup & Shutdown

Prerequisites: Windows 10/11, Python 3.11+, Node.js 24+, Ollama (`ollama pull qwen3:8b`).

```powershell
# 1. Setup virtual environment and install dependencies
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install fastapi httpx pydantic python-dotenv pyyaml uvicorn pytest psutil

# 2. Configure secrets
copy .env.example .env
# Edit .env and set strong random values for AI_OS_API_KEY and AI_OS_INTERNAL_TOKEN

# 3. Start Ollama
ollama serve

# 4. Start AI-OS Gateway (use .cmd wrapper if PowerShell ExecutionPolicy is Restricted)
.\scripts\start_aios.cmd
# Or with PowerShell bypass:
# powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\start_aios.ps1 -WithAgents

# 5. Open the Operations Dashboard
# http://127.0.0.1:8000/ui

# 6. Clean shutdown
.\scripts\stop_aios.cmd
```

## Exact Verification & Test Commands

```powershell
python -m compileall -q gateway services scripts
node --check gateway/app/static/app.js
pytest gateway/tests -v
python -m unittest discover -s services/openhands/tests -t services/openhands -v
python scripts/verify_system.py
python scripts/benchmark_local.py
```

---

## Author & License

**Author:** Muzan Siddig — https://github.com/muzansiddig/AI-OS  
**License:** Add your chosen license (e.g. MIT) before publishing.  
**Disclaimer:** Do not enable unrestricted host execution or expose local services to the public internet without verified OS container isolation and deployment security review.
