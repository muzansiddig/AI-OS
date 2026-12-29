# AI-OS Engineering Architecture & Production Readiness (8 Principles)

This document records the verified implementation of the 8 engineering principles inside the existing AI-OS codebase (`gateway/app/` and `services/`).

## 1. System Architecture
- **Gateway (`gateway/app/main.py`)**: FastAPI control plane exposing authenticated REST/SSE endpoints, rate limiting, request-size caps, correlation IDs (`X-Request-ID`, `X-Trace-ID`), and static web console.
- **Orchestration & Agency (`gateway/app/agency/manager.py`, `gateway/app/supervisor/supervisor.py`, `gateway/app/orchestration/orchestrator.py`)**: Dependency-aware DAG execution (`AgencyManager`), specialist runtime (`SpecialistRuntime`), and bounded service dispatchers (`ServiceDispatcher`).
- **Services (`services/autogpt`, `browser-use`, `crewai`, `open-interpreter`, `openhands`)**: Independent `pyproject.toml` + `uv.lock` service packages with optional heavy SDK extras.

## 2. Concurrency
- **Durable Job Queue (`gateway/app/orchestration/job_queue.py`)**: SQLite WAL + `BEGIN IMMEDIATE` atomic claiming, lease recovery, and cooperative cancellation.
- **Model Concurrency (`gateway/app/orchestration/model_scheduler.py`)**: `threading.BoundedSemaphore(max_concurrency)` shared across all callers.
- **Per-Resource Serialization (`ResourceLockRegistry` in `gateway/app/agency/manager.py`)**: Thread-safe `RLock` registry keyed by `(owner_id, shared_resource_key)` prevents concurrent write races on shared project resources without blocking independent owners.
- **DAG Wave Parallelism**: `ThreadPoolExecutor(max_workers=min(len(ready), 4))` with per-task `Future.result(timeout=task_timeout_seconds)`.

## 3. Fault Tolerance
- **Ollama Circuit Breaker (`ModelScheduler` + `CircuitBreakerRegistry`)**: Opens on consecutive Ollama failures (`failure_threshold=3`) and fails fast (`error_class="circuit_open"`) until `HALF_OPEN` single-flight recovery succeeds.
- **Bounded Retries & DLQ**: `ModelScheduler` retries transient HTTP errors (`408, 429, 500, 502, 503, 504`) and fails fast on `ConnectError` / permanent `4xx`. `JobQueueManager` uses exponential backoff + Dead-Letter Queue (`DEAD_LETTER`).
- **Computer Use Checkpoints**: `ClosedLoopComputerUseRunner` persists step-level checkpoints (`LoopCheckpoint`) with `max_steps`, `total_timeout_seconds`, `max_cost_units`, and `max_attempts_per_step=2`.

## 4. Data Architecture
- **Persistent Storage (`gateway/app/storage/database.py`)**: SQLite WAL (`PRAGMA foreign_keys = ON`), schema migrations, FTS5/BM25 semantic memory (`gateway/app/memory/semantic_memory.py`), and artifact SHA-256 tracking (`gateway/app/artifacts/manager.py`).
- **Caching**:
  - `ModelScheduler` LRU + TTL response cache (`cache_max_entries=128`, `cache_ttl_seconds=300.0`) for deterministic (`temperature == 0.0`) calls.
  - `OCREngine` LRU frame-hash cache (`gateway/app/computer_use/perception/ocr.py`).
- **Temporary Storage Hygiene (`cleanup_expired_temp_files` in `gateway/app/workspace.py`)**: TTL-based cleanup strictly scoped to `workspace/temp`.

## 5. Idempotency
- **Async Jobs**: `jobs(owner_id, idempotency_key)` unique index in SQLite.
- **Agency Runs (`AgencyRunRequest`, `POST /agency/run`, `AgencyManager.run_agency`)**: Supports `idempotency_key` (body field or `Idempotency-Key` HTTP header) backed by `agency_runs(owner_id, idempotency_key)` unique index. Replays return `{..., "idempotent_replay": True}` without re-executing agents.

## 6. Cost Engineering
- **Token & Cost Ledger (`ModelScheduler`)**: Tracks `prompt_tokens`, `completion_tokens`, `total_tokens`, `cache_hits`, and `cost_usd` **per agent (`cost_per_agent`)** and **per run (`run_usage`)** via `ModelScheduler.cost_report(run_id=...)`.
- **Budget Enforcement**: `max_tokens_budget` and `max_cost_usd` fail closed (`error_class="budget_exceeded"`) before dispatching new model calls.
- **Cache Savings**: Deterministic `temperature == 0.0` cache hits return `prompt_tokens=0, cost_usd=0.0`.

## 7. Security
- **Auth & Scopes**: Bearer/API-key auth (`AuthManager`), principal-scoped ownership checks (`OwnershipError`), and `WorkspaceJail` path containment.
- **Execution Isolation**: Fail-closed Docker container sandbox (`DockerSandboxRunner`), `url_validator` SSRF protection, `sanitizer.py` secret redaction & prompt-injection detection, `SecretStore`, and `audit_logs`.

## 8. Evaluation
- **Deterministic AI & Agent Evals (`gateway/app/evaluation/`)**: `DeterministicEvaluator` + `EvaluationSuiteRunner` separate `execution_status`, `ai_quality`, and `agent_quality`.
- **Automated Run Evaluation**: `AgencyManager.run_agency()` emits `cost_summary` and persists an `EvaluationReport` (`evaluation_summary`) for every completed/failed run.
