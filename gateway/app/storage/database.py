"""Lightweight local-first SQLite storage with WAL mode, versioned migrations (v1-v7), FTS5 indexing, bounded pooling, atomic BEGIN IMMEDIATE writes, SAVEPOINT nesting, and backup support."""

from __future__ import annotations

import json
import queue
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from app.config import settings

SCHEMA_VERSION = 8

_MIGRATION_V1 = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL
);
CREATE INDEX IF NOT EXISTS idx_sessions_owner ON sessions(owner_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS session_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content_json TEXT NOT NULL,
    trusted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL,
    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON session_messages(session_id, id ASC);
CREATE INDEX IF NOT EXISTS idx_messages_owner ON session_messages(owner_id);

CREATE TABLE IF NOT EXISTS user_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id TEXT NOT NULL,
    memory_key TEXT NOT NULL,
    memory_value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    trusted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    expires_at REAL,
    UNIQUE(owner_id, memory_key)
);
CREATE INDEX IF NOT EXISTS idx_user_memory_owner ON user_memory(owner_id);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    intent TEXT NOT NULL,
    state TEXT NOT NULL,
    risk_level TEXT NOT NULL DEFAULT 'low',
    requires_approval INTEGER NOT NULL DEFAULT 0,
    approval_status TEXT,
    plan_json TEXT NOT NULL DEFAULT '{}',
    results_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_owner ON tasks(owner_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT,
    task_id TEXT,
    name TEXT NOT NULL,
    path TEXT NOT NULL,
    media_type TEXT NOT NULL DEFAULT 'text/plain',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_artifacts_owner ON artifacts(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT,
    owner_id TEXT,
    event_type TEXT NOT NULL,
    resource TEXT,
    outcome TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC);
"""

_MIGRATION_V2 = """
-- Phase 3: Durable Async Job Queue + Dead-Letter Queue
CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT,
    trace_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    context_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'QUEUED',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_run_at REAL NOT NULL,
    task_id TEXT,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_poll ON jobs(state, next_run_at ASC);

CREATE TABLE IF NOT EXISTS dead_letter_jobs (
    dlq_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    prompt TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    final_error TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    failed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dlq_owner ON dead_letter_jobs(owner_id, failed_at DESC);

-- Phase 4: Agent Execution Records
CREATE TABLE IF NOT EXISTS agent_executions (
    execution_id TEXT PRIMARY KEY,
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    task_id TEXT,
    job_id TEXT,
    service_name TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,
    status_code INTEGER,
    duration_ms REAL NOT NULL DEFAULT 0.0,
    error_code TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exec_owner ON agent_executions(owner_id, created_at DESC);

-- Phase 7: Scoped Project, Preference & Task Long-Term Memory (untrusted data only)
CREATE TABLE IF NOT EXISTS scoped_memory (
    memory_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    scope_id TEXT NOT NULL DEFAULT 'default',
    memory_key TEXT NOT NULL,
    content TEXT NOT NULL,
    tags_json TEXT NOT NULL DEFAULT '[]',
    trusted INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    UNIQUE(owner_id, namespace, scope_id, memory_key)
);
CREATE INDEX IF NOT EXISTS idx_scoped_mem_owner ON scoped_memory(owner_id, namespace, scope_id);
"""

_MIGRATION_V3 = """
-- Phase F & Phase D: Job idempotency deduplication + durable Multi-Agent Agency runs
ALTER TABLE jobs ADD COLUMN idempotency_key TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_owner_idempotency
    ON jobs(owner_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS agency_runs (
    run_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    objective TEXT NOT NULL,
    agency_type TEXT NOT NULL,
    state TEXT NOT NULL,
    plan_json TEXT NOT NULL DEFAULT '{}',
    trace_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    final_report TEXT NOT NULL DEFAULT '',
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agency_runs_owner ON agency_runs(owner_id, updated_at DESC);
"""

_MIGRATION_V4 = """
-- P0.1: Persist caller authorization scopes on async jobs (closes worker privilege escalation)
ALTER TABLE jobs ADD COLUMN scopes_json TEXT NOT NULL DEFAULT '[]';

-- P2: Auditable Hybrid Decision Intelligence Records
CREATE TABLE IF NOT EXISTS decision_records (
    decision_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    run_id TEXT,
    step_id TEXT,
    decision_type TEXT NOT NULL,
    decision_mode TEXT NOT NULL,
    inputs_json TEXT NOT NULL DEFAULT '{}',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    selected_option TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.0,
    constraints_json TEXT NOT NULL DEFAULT '[]',
    explanation TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_owner ON decision_records(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_decisions_type ON decision_records(decision_type, outcome);

-- P3 Memory Provenance & Versioning
ALTER TABLE scoped_memory ADD COLUMN source_agent_id TEXT;
ALTER TABLE scoped_memory ADD COLUMN source_task_id TEXT;
ALTER TABLE scoped_memory ADD COLUMN version INTEGER NOT NULL DEFAULT 1;
"""

_MIGRATION_V5 = """
-- Correction 4: Safe non-idempotent job recovery + persistent system state (kill switch)
ALTER TABLE jobs ADD COLUMN idempotent INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS system_state (
    state_key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);
"""

_MIGRATION_V6 = """
-- Batch 1 (AUD-002, AUD-003, AUD-006): Job leases, action-bound expiring approvals, durable event stream
ALTER TABLE jobs ADD COLUMN worker_id TEXT;
ALTER TABLE jobs ADD COLUMN lease_expires_at REAL;
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(state, lease_expires_at);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    action_name TEXT NOT NULL,
    capability TEXT NOT NULL DEFAULT '',
    params_hash TEXT NOT NULL,
    plan_json TEXT NOT NULL DEFAULT '{}',
    risk_level TEXT NOT NULL DEFAULT 'high',
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT NOT NULL DEFAULT '',
    expires_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, status);
CREATE INDEX IF NOT EXISTS idx_approvals_owner ON approvals(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_approvals_expires ON approvals(status, expires_at);

CREATE TABLE IF NOT EXISTS execution_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    stream_id TEXT NOT NULL,
    stream_type TEXT NOT NULL DEFAULT 'run',
    owner_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'info',
    agent_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exec_events_stream ON execution_events(stream_id, seq ASC);
CREATE INDEX IF NOT EXISTS idx_exec_events_owner ON execution_events(owner_id, seq DESC);
"""

_MIGRATION_V7 = """
-- Batch 4 (AUD-011): SQLite FTS5 full-text index on scoped_memory (lexical retrieval, NOT semantic vectors)
CREATE VIRTUAL TABLE IF NOT EXISTS scoped_memory_fts USING fts5(
    memory_id UNINDEXED,
    owner_id UNINDEXED,
    namespace UNINDEXED,
    scope_id UNINDEXED,
    memory_key,
    content,
    tags_text,
    tokenize = 'unicode61'
);

INSERT INTO scoped_memory_fts (memory_id, owner_id, namespace, scope_id, memory_key, content, tags_text)
SELECT memory_id, owner_id, namespace, scope_id, memory_key, content, tags_json
FROM scoped_memory
WHERE memory_id NOT IN (SELECT memory_id FROM scoped_memory_fts);

CREATE TRIGGER IF NOT EXISTS trg_scoped_memory_ai AFTER INSERT ON scoped_memory BEGIN
    INSERT INTO scoped_memory_fts (memory_id, owner_id, namespace, scope_id, memory_key, content, tags_text)
    VALUES (new.memory_id, new.owner_id, new.namespace, new.scope_id, new.memory_key, new.content, new.tags_json);
END;

CREATE TRIGGER IF NOT EXISTS trg_scoped_memory_ad AFTER DELETE ON scoped_memory BEGIN
    DELETE FROM scoped_memory_fts WHERE memory_id = old.memory_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_scoped_memory_au AFTER UPDATE ON scoped_memory BEGIN
    DELETE FROM scoped_memory_fts WHERE memory_id = old.memory_id;
    INSERT INTO scoped_memory_fts (memory_id, owner_id, namespace, scope_id, memory_key, content, tags_text)
    VALUES (new.memory_id, new.owner_id, new.namespace, new.scope_id, new.memory_key, new.content, new.tags_json);
END;
"""

_MIGRATION_V8 = """
-- Visual Desktop Control: owner-delegated desktop sessions, independent scoped permissions, step audit trail, and separate sensitive action approvals
CREATE TABLE IF NOT EXISTS desktop_sessions (
    session_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    step_id TEXT,
    owner_id TEXT NOT NULL,
    allowed_apps_json TEXT NOT NULL DEFAULT '[]',
    allowed_domains_json TEXT NOT NULL DEFAULT '[]',
    allowed_actions_json TEXT NOT NULL DEFAULT '[]',
    plan_json TEXT NOT NULL DEFAULT '[]',
    plan_digest TEXT NOT NULL,
    approval_id TEXT,
    approval_status TEXT NOT NULL DEFAULT 'pending',
    approved_by TEXT,
    approved_at REAL,
    approval_source TEXT,
    approval_location TEXT,
    allow_full_screenshot INTEGER NOT NULL DEFAULT 0,
    max_actions INTEGER NOT NULL DEFAULT 50,
    actions_executed INTEGER NOT NULL DEFAULT 0,
    active_app TEXT,
    active_window_id TEXT,
    active_window_title TEXT,
    state TEXT NOT NULL DEFAULT 'PENDING_APPROVAL',
    expires_at REAL NOT NULL,
    lease_version INTEGER NOT NULL DEFAULT 1,
    started_at REAL,
    stopped_at REAL,
    stop_reason TEXT,
    failure_reason TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_desktop_sessions_owner ON desktop_sessions(owner_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_desktop_sessions_state ON desktop_sessions(state, expires_at);

CREATE TABLE IF NOT EXISTS desktop_permissions (
    permission_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    permission TEXT NOT NULL,
    scope_type TEXT NOT NULL,
    scope_value TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    granted_by TEXT,
    granted_at REAL,
    expires_at REAL NOT NULL,
    revoked_at REAL,
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES desktop_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_desktop_perms_session ON desktop_permissions(session_id, permission, status);
CREATE INDEX IF NOT EXISTS idx_desktop_perms_owner ON desktop_permissions(owner_id, status, expires_at);

CREATE TABLE IF NOT EXISTS desktop_action_steps (
    step_record_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL,
    step_id TEXT,
    owner_id TEXT NOT NULL,
    action TEXT NOT NULL,
    permission_used TEXT NOT NULL,
    app_name TEXT,
    window_id TEXT,
    window_title TEXT,
    target_identifier TEXT,
    status TEXT NOT NULL,
    before_artifact_id TEXT,
    after_artifact_id TEXT,
    duration_ms REAL,
    failure_or_stop_reason TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES desktop_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_desktop_steps_session ON desktop_action_steps(session_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_desktop_steps_owner ON desktop_action_steps(owner_id, created_at DESC);

CREATE TABLE IF NOT EXISTS desktop_action_approvals (
    action_approval_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    target_resource TEXT NOT NULL,
    content_digest TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    expires_at REAL NOT NULL,
    decided_by TEXT,
    decided_at REAL,
    created_at REAL NOT NULL,
    FOREIGN KEY (session_id) REFERENCES desktop_sessions(session_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_desktop_act_approvals_session ON desktop_action_approvals(session_id, status);
"""


class Database:
    """Thread-safe SQLite database wrapper with WAL mode, bounded Queue pool, atomic BEGIN IMMEDIATE writes, SAVEPOINT nested transactions, and backup."""

    def __init__(self, db_path: Path | str | None = None, *, pool_size: int = 6) -> None:
        self.db_path = Path(db_path or settings.db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._pool_size = max(1, int(pool_size))
        self._pool: queue.Queue[sqlite3.Connection] = queue.Queue(maxsize=self._pool_size)
        self._pool_lock = threading.Lock()
        self._local = threading.local()
        self._all_conns: set[sqlite3.Connection] = set()
        self._closed = False
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        # isolation_level=None enables explicit BEGIN / BEGIN IMMEDIATE / SAVEPOINT control
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _checkout(self) -> sqlite3.Connection:
        try:
            conn = self._pool.get_nowait()
            try:
                conn.execute("SELECT 1")
                return conn
            except sqlite3.Error:
                with self._pool_lock:
                    self._all_conns.discard(conn)
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
        except queue.Empty:
            pass

        with self._pool_lock:
            if len(self._all_conns) < self._pool_size:
                conn = self._connect()
                self._all_conns.add(conn)
                return conn

        conn = self._pool.get(timeout=15.0)
        return conn

    def _checkin(self, conn: sqlite3.Connection) -> None:
        if self._closed:
            with self._pool_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass
            return
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            with self._pool_lock:
                self._all_conns.discard(conn)
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close_connections(self) -> None:
        with self._pool_lock:
            self._closed = True
            while True:
                try:
                    c = self._pool.get_nowait()
                    try:
                        c.close()
                    except sqlite3.Error:
                        pass
                except queue.Empty:
                    break
            for c in list(self._all_conns):
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            self._all_conns.clear()
        self._local.active_conn = None
        self._local.tx_depth = 0

    def __del__(self) -> None:
        try:
            self.close_connections()
        except Exception:
            pass

    @staticmethod
    def _begin_with_retry(conn: sqlite3.Connection, *, immediate: bool) -> None:
        stmt = "BEGIN IMMEDIATE" if immediate else "BEGIN"
        deadline = time.monotonic() + 8.0
        delay = 0.005
        while True:
            try:
                conn.execute(stmt)
                return
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                    time.sleep(delay)
                    delay = min(0.1, delay * 1.5)
                    continue
                raise

    @contextmanager
    def connection(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        """Checkout a pooled connection without global lock serialization; supports SAVEPOINT nesting."""
        depth = int(getattr(self._local, "tx_depth", 0))
        if depth > 0:
            # Nested transaction on same thread: use SAVEPOINT so inner exit NEVER commits outer tx!
            conn: sqlite3.Connection = self._local.active_conn
            next_depth = depth + 1
            sp_name = f"sp_{next_depth}"
            self._local.tx_depth = next_depth
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                yield conn
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            except Exception:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                raise
            finally:
                self._local.tx_depth = depth
            return

        conn = self._checkout()
        self._local.active_conn = conn
        self._local.tx_depth = 1
        try:
            self._begin_with_retry(conn, immediate=immediate)
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            self._local.active_conn = None
            self._local.tx_depth = 0
            self._checkin(conn)

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Atomic write transaction acquiring SQLite RESERVED lock upfront via BEGIN IMMEDIATE."""
        with self.connection(immediate=True) as conn:
            yield conn

    def _init_schema(self) -> None:
        conn = self._checkout()
        try:
            conn.executescript(_MIGRATION_V1)
            for version, script in (
                (1, None),
                (2, _MIGRATION_V2),
                (3, _MIGRATION_V3),
                (4, _MIGRATION_V4),
                (5, _MIGRATION_V5),
                (6, _MIGRATION_V6),
                (7, _MIGRATION_V7),
                (8, _MIGRATION_V8),
            ):
                row = conn.execute(
                    "SELECT version FROM schema_migrations WHERE version = ?", (version,)
                ).fetchone()
                if row is None:
                    if script:
                        conn.executescript(script)
                    conn.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                        (version, time.time()),
                    )
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
        finally:
            self._checkin(conn)

    def schema_version(self) -> int:
        with self.connection() as conn:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            return int(row["v"]) if row and row["v"] is not None else 0

    def is_healthy(self) -> bool:
        try:
            with self.connection() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def record_audit(
        self,
        event_type: str,
        outcome: str,
        owner_id: str | None = None,
        request_id: str | None = None,
        resource: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (request_id, owner_id, event_type, resource, outcome, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    owner_id,
                    event_type,
                    resource,
                    outcome,
                    json.dumps(details or {}, ensure_ascii=False, default=str),
                    time.time(),
                ),
            )

    def record_agent_execution(
        self,
        *,
        execution_id: str,
        trace_id: str,
        span_id: str,
        owner_id: str,
        service_name: str,
        status: str,
        duration_ms: float,
        attempt: int = 1,
        task_id: str | None = None,
        job_id: str | None = None,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_executions (
                    execution_id, trace_id, span_id, owner_id, task_id, job_id,
                    service_name, attempt, status, status_code, duration_ms, error_code, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution_id,
                    trace_id,
                    span_id,
                    owner_id,
                    task_id,
                    job_id,
                    service_name,
                    attempt,
                    status,
                    status_code,
                    round(duration_ms, 2),
                    error_code,
                    time.time(),
                ),
            )

    def list_agent_executions(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        with self.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_executions
                WHERE owner_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (owner_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_audit_logs(self, owner_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self.connection() as conn:
            if owner_id:
                rows = conn.execute(
                    "SELECT * FROM audit_logs WHERE owner_id = ? ORDER BY id DESC LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r["id"],
                "request_id": r["request_id"],
                "owner_id": r["owner_id"],
                "event_type": r["event_type"],
                "resource": r["resource"],
                "outcome": r["outcome"],
                "details": json.loads(r["details_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def purge_expired(self, now: float | None = None) -> dict[str, int]:
        ts = now if now is not None else time.time()
        with self.connection() as conn:
            cur_msg = conn.execute(
                "DELETE FROM session_messages WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            )
            cur_mem = conn.execute(
                "DELETE FROM user_memory WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            )
            cur_scoped = conn.execute(
                "DELETE FROM scoped_memory WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            )
            cur_sess = conn.execute(
                "DELETE FROM sessions WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (ts,),
            )
            return {
                "messages_deleted": cur_msg.rowcount,
                "user_memory_deleted": cur_mem.rowcount,
                "scoped_memory_deleted": cur_scoped.rowcount,
                "sessions_deleted": cur_sess.rowcount,
            }

    def record_decision(
        self,
        *,
        decision_id: str,
        owner_id: str,
        decision_type: str,
        decision_mode: str,
        selected_option: str,
        confidence: float,
        explanation: str,
        inputs: dict[str, Any] | None = None,
        candidates: list[dict[str, Any]] | None = None,
        constraints: list[str] | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        outcome: str = "pending",
    ) -> None:
        now = time.time()
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO decision_records (
                    decision_id, owner_id, run_id, step_id, decision_type, decision_mode,
                    inputs_json, candidates_json, selected_option, confidence,
                    constraints_json, explanation, outcome, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(decision_id) DO UPDATE SET
                    outcome = excluded.outcome,
                    updated_at = excluded.updated_at
                """,
                (
                    decision_id,
                    owner_id,
                    run_id,
                    step_id,
                    decision_type,
                    decision_mode,
                    json.dumps(inputs or {}, ensure_ascii=False, default=str),
                    json.dumps(candidates or [], ensure_ascii=False, default=str),
                    selected_option,
                    round(float(confidence), 4),
                    json.dumps(constraints or [], ensure_ascii=False, default=str),
                    explanation[:1000],
                    outcome,
                    now,
                    now,
                ),
            )

    def update_decision_outcome(self, decision_id: str, outcome: str) -> None:
        with self.connection() as conn:
            conn.execute(
                "UPDATE decision_records SET outcome = ?, updated_at = ? WHERE decision_id = ?",
                (outcome, time.time(), decision_id),
            )

    def list_decisions(
        self,
        owner_id: str,
        *,
        decision_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        with self.connection() as conn:
            if decision_type:
                rows = conn.execute(
                    "SELECT * FROM decision_records WHERE owner_id = ? AND decision_type = ? ORDER BY created_at DESC LIMIT ?",
                    (owner_id, decision_type, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM decision_records WHERE owner_id = ? ORDER BY created_at DESC LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
        return [
            {
                "decision_id": r["decision_id"],
                "owner_id": r["owner_id"],
                "run_id": r["run_id"],
                "step_id": r["step_id"],
                "decision_type": r["decision_type"],
                "decision_mode": r["decision_mode"],
                "inputs": json.loads(r["inputs_json"] or "{}"),
                "candidates": json.loads(r["candidates_json"] or "[]"),
                "selected_option": r["selected_option"],
                "confidence": r["confidence"],
                "constraints": json.loads(r["constraints_json"] or "[]"),
                "explanation": r["explanation"],
                "outcome": r["outcome"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def get_system_state(self, key: str, default: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute("SELECT value_json FROM system_state WHERE state_key = ?", (key,)).fetchone()
        if row is None:
            return dict(default or {})
        try:
            data = json.loads(row["value_json"] or "{}")
            return data if isinstance(data, dict) else dict(default or {})
        except json.JSONDecodeError:
            return dict(default or {})

    def resolve_stream_owner(self, stream_id: str) -> str | None:
        """Resolve authoritative owner_id for a run_id, job_id, task_id, or persisted event stream."""
        with self.connection() as conn:
            for query in (
                "SELECT owner_id FROM jobs WHERE job_id = ? LIMIT 1",
                "SELECT owner_id FROM agency_runs WHERE run_id = ? LIMIT 1",
                "SELECT owner_id FROM tasks WHERE task_id = ? LIMIT 1",
                "SELECT owner_id FROM execution_events WHERE stream_id = ? ORDER BY seq ASC LIMIT 1",
            ):
                row = conn.execute(query, (stream_id,)).fetchone()
                if row is not None:
                    return str(row["owner_id"])
        return None

    def set_system_state(self, key: str, value: dict[str, Any]) -> None:
        with self.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO system_state (state_key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(state_key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False, default=str), time.time()),
            )

    def backup_to(self, destination: Path | str) -> Path:
        dest = Path(destination).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        src_conn = self._connect()
        dst_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return dest


db = Database()
