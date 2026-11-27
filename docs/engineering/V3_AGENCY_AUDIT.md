# AI-OS Agency Platform Audit & Prioritized Defect Register (Phase A)

**Audit Date:** 2026-11-23  
**Baseline:** AI-OS V2 (M0–M9 + Phases 3–8, 43 pytest + 3 OpenHands tests passing)

## Subsystem Verification Matrix

| Subsystem | Exists? | Connected? | Real Ops? | Persists? | Permissions? | Concurrency? | Tests? | Gap / Defect |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Gateway & Auth | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Live TCP startup blocked in sandbox |
| Multilingual Intent Engine | Yes | Yes | Yes | Yes | Yes | Yes | Yes (51 cases) | — |
| Orchestrator & DAG Planner | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Needs full 12-agent Agency Manager & review/revision loop (**P1-01**) |
| Executable Local Tools | Partial | Partial | Partial | Partial | Yes | Yes | Partial | `ToolRegistry` validates schemas for external services, but lacks real executable local tools for file I/O, CSV analysis, SVG charts, test execution, static security scan, and SQLite project ops (**P1-02**) |
| Async Job Queue & DLQ | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Missing crash recovery for orphaned `RUNNING` jobs after restart (**P1-03**) and missing `idempotency_key` deduplication (**P1-04**) |
| Centralized Model Scheduler | Partial | Partial | Partial | N/A | N/A | Partial | No | Semaphore exists inside `Client`, needs dedicated `ModelScheduler` with queue, token/time budget, and stats shared across all 12 specialist agents (**P2-01**) |
| Lexical Memory Store | Yes | Yes | Yes | Yes | Yes | Yes | Yes | Module/docs labeled `semantic_memory` when retrieval is lexical BM25 + char n-gram (must be honestly named lexical retrieval) (**P2-02**) |
| Startup/Shutdown Automation | Partial | No | No | N/A | N/A | N/A | No | Missing repeatable Windows `start_aios.ps1` / `stop_aios.ps1` scripts (**P2-03**) |
| Operations Dashboard (`/ui`) | Yes | Yes | Yes | Yes | Yes | N/A | Static check | Needs Agency Studio tab to launch/monitor multi-agent runs, review loops, and tool executions (**P3-01**); live browser test blocked in sandbox |

## Prioritized Defect List

- **P0 (Critical Security / Data Loss):** None remaining from M0–M9 (all F-01..F-11 and D-01..D-08 resolved).
- **P1-01:** Missing genuine Multi-Agent Agency Manager + 12 distinct Specialist Agents + Reviewer-and-Correction revision loop.
- **P1-02:** Missing real local `ToolExecutor` executing file ops, CSV/JSON analysis, SVG charts, sandboxed `pytest`/`unittest`, AST security scanning, workspace SQLite, and inter-agent artifact handoffs.
- **P1-03:** `JobQueueManager` lacks startup crash recovery for jobs left in `RUNNING` state after a Gateway restart.
- **P1-04:** `JobQueueManager.enqueue()` lacks `idempotency_key` deduplication to prevent duplicate job execution.
- **P2-01:** Missing centralized `ModelScheduler` coordinating bounded inference across specialist agents with telemetry and graceful offline degradation.
- **P2-02:** Misleading "semantic search" naming for lexical BM25 + character n-gram retrieval (`semantic_memory.py` / `README.md`).
- **P2-03:** Missing repeatable Windows startup/shutdown scripts (`scripts/start_aios.ps1`, `scripts/stop_aios.ps1`).
- **P3-01:** Dashboard lacks interactive Agency Studio tab for launching/inspecting multi-agent Agency runs and reviewer revision traces.
