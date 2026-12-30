"""Durable local-first Async Job Queue, Background Worker, Atomic Claiming, Lease Recovery, Exponential Backoff, and Dead-Letter Queue.

Implements Workstream A durability and concurrency guarantees on SQLite WAL without requiring
an external Redis broker on local 16 GB workstations, while enforcing strict state transitions.
"""

from __future__ import annotations

import json
import os
import random
import sqlite3
import threading
import time
import uuid
from enum import Enum
from typing import Any, Callable, Iterable

from app.core.logger import logger
from app.memory.session import OwnershipError
from app.observability.event_bus import ExecutionEventBus, execution_event_bus
from app.observability.metrics import metrics
from app.storage.database import Database, db as default_db


class JobState(str, Enum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    INTERRUPTED_NEEDS_REVIEW = "INTERRUPTED_NEEDS_REVIEW"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    DEAD_LETTER = "DEAD_LETTER"
    CANCELLED = "CANCELLED"


VALID_JOB_TRANSITIONS: dict[JobState, frozenset[JobState]] = {
    JobState.QUEUED: frozenset({JobState.RUNNING, JobState.CANCELLED}),
    JobState.RETRY_SCHEDULED: frozenset({JobState.RUNNING, JobState.CANCELLED}),
    JobState.RUNNING: frozenset(
        {
            JobState.COMPLETED,
            JobState.WAITING_FOR_APPROVAL,
            JobState.RETRY_SCHEDULED,
            JobState.FAILED,
            JobState.DEAD_LETTER,
            JobState.CANCELLED,
            JobState.INTERRUPTED_NEEDS_REVIEW,
        }
    ),
    JobState.WAITING_FOR_APPROVAL: frozenset(
        {JobState.QUEUED, JobState.RUNNING, JobState.COMPLETED, JobState.FAILED, JobState.CANCELLED}
    ),
    JobState.INTERRUPTED_NEEDS_REVIEW: frozenset({JobState.QUEUED, JobState.CANCELLED}),
    JobState.COMPLETED: frozenset(),
    JobState.FAILED: frozenset(),
    JobState.DEAD_LETTER: frozenset(),
    JobState.CANCELLED: frozenset(),
}

TERMINAL_JOB_STATES = frozenset({JobState.COMPLETED, JobState.FAILED, JobState.DEAD_LETTER, JobState.CANCELLED})

JobExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]


class JobQueueManager:
    """SQLite-backed durable job queue with atomic claiming, lease expiration, retries, cancellation, DLQ, and durable events."""

    def __init__(
        self,
        database: Database | None = None,
        *,
        event_bus: ExecutionEventBus | None = None,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        poll_interval_seconds: float = 0.25,
        default_lease_seconds: float = 300.0,
        worker_id: str | None = None,
    ) -> None:
        self._db = database or default_db
        if event_bus is not None:
            self._event_bus = event_bus
        elif database is None or database is default_db:
            self._event_bus = execution_event_bus
        else:
            self._event_bus = ExecutionEventBus(database=self._db)
        self.base_backoff_seconds = max(0.01, base_backoff_seconds)
        self.max_backoff_seconds = max(self.base_backoff_seconds, max_backoff_seconds)
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self.default_lease_seconds = max(1.0, float(default_lease_seconds))
        self.worker_id = worker_id or f"worker_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._executor: JobExecutorFn | None = None
        self._lock = threading.Lock()

    def _emit(
        self,
        job_id: str,
        owner_id: str,
        event_type: str,
        *,
        status: str = "info",
        stage: str = "lifecycle",
        payload: dict[str, Any] | None = None,
    ) -> None:
        try:
            self._event_bus.emit(
                run_id=job_id,
                owner_id=owner_id,
                stage=stage,
                event_type=event_type,
                status=status,
                payload=payload or {},
                stream_type="job",
            )
        except Exception as exc:
            logger.debug(f"Failed to emit job event: {exc}")

    @staticmethod
    def can_transition(current: JobState, target: JobState) -> bool:
        return current == target or target in VALID_JOB_TRANSITIONS.get(current, frozenset())

    def compute_backoff(self, attempt: int, *, use_jitter: bool = False) -> float:
        """Exponential backoff: base * 2^(attempt-1), capped at max_backoff_seconds (optional bounded jitter)."""
        delay = min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** max(0, attempt - 1)))
        if use_jitter:
            delay = min(self.max_backoff_seconds, random.uniform(delay * 0.85, delay * 1.15))
        return round(delay, 3)

    def enqueue(
        self,
        *,
        owner_id: str,
        prompt: str,
        session_id: str | None = None,
        context: dict[str, Any] | None = None,
        max_attempts: int = 3,
        trace_id: str | None = None,
        idempotency_key: str | None = None,
        scopes: Iterable[str] | None = None,
        idempotent: bool = True,
    ) -> dict[str, Any]:
        clean_idem = (idempotency_key or "").strip()[:128] or None
        job_id = f"job_{uuid.uuid4().hex[:14]}"
        tid = trace_id or f"tr_{uuid.uuid4().hex[:16]}"
        now = time.time()
        bounded_attempts = max(1, min(int(max_attempts), 5))
        clean_scopes = sorted({str(s).strip() for s in (scopes or []) if str(s).strip()})

        try:
            with self._db.write_transaction() as conn:
                if clean_idem:
                    existing = conn.execute(
                        "SELECT * FROM jobs WHERE owner_id = ? AND idempotency_key = ?",
                        (owner_id, clean_idem),
                    ).fetchone()
                    if existing is not None:
                        rec = self._row_to_job(existing)
                        rec["deduplicated"] = True
                        return rec

                conn.execute(
                    """
                    INSERT INTO jobs (
                        job_id, owner_id, session_id, trace_id, prompt, context_json,
                        state, attempts, max_attempts, next_run_at, idempotency_key,
                        scopes_json, idempotent, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        owner_id,
                        session_id,
                        tid,
                        prompt,
                        json.dumps(context or {}, ensure_ascii=False, default=str),
                        JobState.QUEUED.value,
                        bounded_attempts,
                        now,
                        clean_idem,
                        json.dumps(clean_scopes, ensure_ascii=False),
                        1 if idempotent else 0,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError:
            if clean_idem:
                with self._db.connection() as conn:
                    existing = conn.execute(
                        "SELECT * FROM jobs WHERE owner_id = ? AND idempotency_key = ?",
                        (owner_id, clean_idem),
                    ).fetchone()
                if existing is not None:
                    rec = self._row_to_job(existing)
                    rec["deduplicated"] = True
                    return rec
            raise

        self._db.record_audit("job_enqueued", "queued", owner_id=owner_id, request_id=tid, resource=job_id)
        self._emit(
            job_id,
            owner_id,
            "job_queued",
            status="queued",
            payload={"max_attempts": bounded_attempts, "idempotent": idempotent, "trace_id": tid},
        )
        rec = self.get_job(owner_id, job_id)  # type: ignore[assignment]
        assert rec is not None
        rec["deduplicated"] = False
        return rec

    def _recover_running_rows(
        self,
        *,
        only_expired: bool,
        now: float | None = None,
    ) -> dict[str, list[str]]:
        ts = now if now is not None else time.time()
        requeued: list[str] = []
        dead_lettered: list[str] = []
        needs_review: list[str] = []
        audit_events: list[tuple[str, str, str, str, str, dict[str, Any]]] = []
        bus_events: list[tuple[str, str, str, str, dict[str, Any]]] = []

        with self._db.write_transaction() as conn:
            if only_expired:
                orphans = conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE state = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                    """,
                    (JobState.RUNNING.value, ts),
                ).fetchall()
            else:
                orphans = conn.execute(
                    "SELECT * FROM jobs WHERE state = ?",
                    (JobState.RUNNING.value,),
                ).fetchall()

            reason_prefix = "Job lease expired before completion" if only_expired else "Interrupted by process restart"

            for row in orphans:
                job = self._row_to_job(row)
                jid = job["job_id"]
                if not job.get("idempotent", True):
                    cur = conn.execute(
                        """
                        UPDATE jobs
                        SET state = ?, error = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE job_id = ? AND state = ?
                        """,
                        (
                            JobState.INTERRUPTED_NEEDS_REVIEW.value,
                            f"Non-idempotent job ({reason_prefix.lower()}); manual review required before re-running.",
                            ts,
                            jid,
                            JobState.RUNNING.value,
                        ),
                    )
                    if cur.rowcount == 1:
                        needs_review.append(jid)
                        audit_events.append(
                            ("job_recovered_needs_review", "interrupted_needs_review", job["owner_id"], job["trace_id"], jid, {"only_expired": only_expired})
                        )
                        bus_events.append(
                            (jid, job["owner_id"], "job_interrupted", "needs_review", {"reason": reason_prefix})
                        )
                    continue

                if int(job["attempts"]) < int(job["max_attempts"]):
                    cur = conn.execute(
                        """
                        UPDATE jobs
                        SET state = ?, error = ?, next_run_at = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?
                        WHERE job_id = ? AND state = ?
                        """,
                        (
                            JobState.RETRY_SCHEDULED.value,
                            f"{reason_prefix}; re-scheduled for execution.",
                            ts,
                            ts,
                            jid,
                            JobState.RUNNING.value,
                        ),
                    )
                    if cur.rowcount == 1:
                        requeued.append(jid)
                        audit_events.append(
                            (
                                "job_recovered_after_restart" if not only_expired else "job_lease_reclaimed",
                                "retry_scheduled",
                                job["owner_id"],
                                job["trace_id"],
                                jid,
                                {"attempts": job["attempts"], "max_attempts": job["max_attempts"]},
                            )
                        )
                        bus_events.append(
                            (jid, job["owner_id"], "job_retry_scheduled", "retry_scheduled", {"reason": reason_prefix, "attempt": job["attempts"]})
                        )
                else:
                    dlq_id = f"dlq_{uuid.uuid4().hex[:14]}"
                    err_msg = f"{reason_prefix} after exhausting maximum attempts."
                    cur = conn.execute(
                        """
                        UPDATE jobs
                        SET state = ?, error = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?, completed_at = ?
                        WHERE job_id = ? AND state = ?
                        """,
                        (JobState.DEAD_LETTER.value, err_msg, ts, ts, jid, JobState.RUNNING.value),
                    )
                    if cur.rowcount == 1:
                        conn.execute(
                            """
                            INSERT INTO dead_letter_jobs (
                                dlq_id, job_id, owner_id, prompt, attempts, final_error, payload_json, failed_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                dlq_id,
                                jid,
                                job["owner_id"],
                                job["prompt"],
                                int(job["attempts"]),
                                err_msg,
                                json.dumps(job.get("context", {}), ensure_ascii=False, default=str),
                                ts,
                            ),
                        )
                        dead_lettered.append(jid)
                        audit_events.append(
                            ("job_dead_lettered", "dead_letter", job["owner_id"], job["trace_id"], jid, {"dlq_id": dlq_id, "attempts": job["attempts"]})
                        )
                        bus_events.append(
                            (jid, job["owner_id"], "job_dead_lettered", "dead_letter", {"dlq_id": dlq_id, "error": err_msg})
                        )

        for ev_type, outcome, owner, tid, jid, details in audit_events:
            self._db.record_audit(ev_type, outcome, owner_id=owner, request_id=tid, resource=jid, details=details)
        for jid, owner, ev_type, st, payload in bus_events:
            self._emit(jid, owner, ev_type, status=st, payload=payload)

        return {"requeued": requeued, "dead_lettered": dead_lettered, "needs_review": needs_review}

    def recover_interrupted_jobs(self, now: float | None = None) -> dict[str, list[str]]:
        """Deterministically recover all jobs orphaned in RUNNING state after a Gateway crash or restart."""
        return self._recover_running_rows(only_expired=False, now=now)

    def reclaim_expired_leases(self, now: float | None = None) -> dict[str, list[str]]:
        """Reclaim RUNNING jobs whose worker lease has expired without requiring a process restart."""
        return self._recover_running_rows(only_expired=True, now=now)

    def get_job(self, owner_id: str, job_id: str) -> dict[str, Any] | None:
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        if row["owner_id"] != owner_id:
            raise OwnershipError("Job belongs to a different principal.")
        return self._row_to_job(row)

    def list_jobs(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE owner_id = ? ORDER BY created_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def list_dead_letters(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM dead_letter_jobs WHERE owner_id = ? ORDER BY failed_at DESC LIMIT ?",
                (owner_id, limit),
            ).fetchall()
        return [
            {
                "dlq_id": r["dlq_id"],
                "job_id": r["job_id"],
                "owner_id": r["owner_id"],
                "prompt": r["prompt"],
                "attempts": r["attempts"],
                "final_error": r["final_error"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "failed_at": r["failed_at"],
            }
            for r in rows
        ]

    def cancel_job(self, owner_id: str, job_id: str) -> dict[str, Any]:
        now = time.time()
        cancelled_now = False
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Job '{job_id}' not found.")
            if row["owner_id"] != owner_id:
                raise OwnershipError("Job belongs to a different principal.")
            current_state = JobState(row["state"])
            if current_state in TERMINAL_JOB_STATES:
                return self._row_to_job(row)
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = ?, error = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?, completed_at = ?
                WHERE job_id = ? AND state NOT IN ('COMPLETED', 'FAILED', 'DEAD_LETTER', 'CANCELLED')
                """,
                (JobState.CANCELLED.value, "Cancelled by user.", now, now, job_id),
            )
            cancelled_now = cur.rowcount == 1
            updated = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if cancelled_now:
            metrics.record_job_cancellation()
            self._db.record_audit("job_cancelled", "cancelled", owner_id=owner_id, resource=job_id)
            self._emit(job_id, owner_id, "job_cancelled", status="cancelled", payload={"reason": "Cancelled by user."})
        return self._row_to_job(updated)

    def claim_next_due_job(
        self,
        now: float | None = None,
        *,
        worker_id: str | None = None,
        lease_seconds: float | None = None,
    ) -> dict[str, Any] | None:
        """Atomically claim the next due QUEUED/RETRY_SCHEDULED job under BEGIN IMMEDIATE with worker lease."""
        ts = now if now is not None else time.time()
        wid = worker_id or self.worker_id
        lease_until = ts + (lease_seconds if lease_seconds is not None else self.default_lease_seconds)

        with self._db.write_transaction() as conn:
            row = conn.execute(
                """
                SELECT * FROM jobs
                WHERE state IN ('QUEUED', 'RETRY_SCHEDULED') AND next_run_at <= ?
                ORDER BY next_run_at ASC, created_at ASC
                LIMIT 1
                """,
                (ts,),
            ).fetchone()
            if row is None:
                return None
            new_attempts = int(row["attempts"]) + 1
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = ?, attempts = ?, worker_id = ?, lease_expires_at = ?,
                    started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE job_id = ? AND state IN ('QUEUED', 'RETRY_SCHEDULED')
                """,
                (JobState.RUNNING.value, new_attempts, wid, lease_until, ts, ts, row["job_id"]),
            )
            if cur.rowcount != 1:
                return None
            claimed = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
            job = self._row_to_job(claimed)

        self._emit(
            job["job_id"],
            job["owner_id"],
            "job_started",
            status="running",
            payload={"attempt": job["attempts"], "worker_id": wid, "lease_expires_at": lease_until},
        )
        return job

    def renew_lease(self, job_id: str, *, worker_id: str | None = None, lease_seconds: float | None = None, now: float | None = None) -> bool:
        """Extend the lease for a RUNNING job owned by `worker_id`."""
        ts = now if now is not None else time.time()
        wid = worker_id or self.worker_id
        lease_until = ts + (lease_seconds if lease_seconds is not None else self.default_lease_seconds)
        with self._db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE jobs SET lease_expires_at = ?, updated_at = ?
                WHERE job_id = ? AND state = ? AND worker_id = ?
                """,
                (lease_until, ts, job_id, JobState.RUNNING.value, wid),
            )
            return cur.rowcount == 1

    def process_one(self, executor: JobExecutorFn, now: float | None = None) -> dict[str, Any] | None:
        """Claim and execute a single due job with atomic state guards, retry/backoff, and DLQ handoff."""
        job = self.claim_next_due_job(now=now)
        if job is None:
            return None

        job_id = job["job_id"]
        owner_id = job["owner_id"]

        try:
            outcome = executor(job)
            latest = self.get_job(owner_id, job_id)
            if latest and latest["state"] == JobState.CANCELLED.value:
                return latest

            task_state = str(outcome.get("state", "COMPLETED"))
            retryable = bool(outcome.get("retryable", False))
            if task_state == "WAITING_FOR_APPROVAL":
                updated = self._finish_job(
                    job_id,
                    JobState.WAITING_FOR_APPROVAL,
                    task_id=outcome.get("task_id"),
                    result=outcome,
                )
                if updated:
                    self._emit(
                        job_id,
                        owner_id,
                        "job_waiting_approval",
                        status="waiting_for_approval",
                        payload={"task_id": outcome.get("task_id")},
                    )
            elif task_state == "COMPLETED" or outcome.get("success") is True:
                updated = self._finish_job(
                    job_id,
                    JobState.COMPLETED,
                    task_id=outcome.get("task_id"),
                    result=outcome,
                )
                if updated:
                    self._emit(
                        job_id,
                        owner_id,
                        "job_completed",
                        status="completed",
                        payload={"task_id": outcome.get("task_id")},
                    )
            else:
                err_msg = str(outcome.get("error") or outcome.get("response") or "Job execution failed.")
                self._handle_failure(job, err_msg, retryable=retryable, now=now)
        except Exception as exc:
            self._handle_failure(job, str(exc)[:300], retryable=True, now=now)

        return self.get_job(owner_id, job_id)

    def _finish_job(
        self,
        job_id: str,
        state: JobState,
        *,
        task_id: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> bool:
        """Atomically transition RUNNING -> target state; returns False if job was concurrently cancelled."""
        now = time.time()
        done_ts = now if state in {JobState.COMPLETED, JobState.FAILED, JobState.DEAD_LETTER} else None
        with self._db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = ?, task_id = COALESCE(?, task_id),
                    result_json = ?, error = ?, worker_id = NULL, lease_expires_at = NULL,
                    updated_at = ?, completed_at = COALESCE(?, completed_at)
                WHERE job_id = ? AND state = ?
                """,
                (
                    state.value,
                    task_id,
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    error,
                    now,
                    done_ts,
                    job_id,
                    JobState.RUNNING.value,
                ),
            )
            return cur.rowcount == 1

    def _handle_failure(
        self,
        job: dict[str, Any],
        error_message: str,
        *,
        retryable: bool,
        now: float | None = None,
    ) -> None:
        ts = now if now is not None else time.time()
        job_id = job["job_id"]
        attempt = int(job["attempts"])
        max_attempts = int(job["max_attempts"])

        if retryable and attempt < max_attempts:
            delay = self.compute_backoff(attempt)
            with self._db.write_transaction() as conn:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET state = ?, error = ?, next_run_at = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE job_id = ? AND state = ?
                    """,
                    (JobState.RETRY_SCHEDULED.value, error_message, ts + delay, ts, job_id, JobState.RUNNING.value),
                )
                if cur.rowcount != 1:
                    return
            metrics.record_job_retry("retryable_job_failure")
            self._db.record_audit(
                "job_retry_scheduled",
                "retry_scheduled",
                owner_id=job["owner_id"],
                request_id=job["trace_id"],
                resource=job_id,
                details={"attempt": attempt, "backoff_seconds": delay, "error": error_message[:200]},
            )
            self._emit(
                job_id,
                job["owner_id"],
                "job_retry_scheduled",
                status="retry_scheduled",
                payload={"attempt": attempt, "backoff_seconds": delay, "error": error_message[:200]},
            )
            return

        # Exhausted retries or non-retryable failure -> move to Dead-Letter Queue (DLQ)
        dlq_id = f"dlq_{uuid.uuid4().hex[:14]}"
        with self._db.write_transaction() as conn:
            cur = conn.execute(
                """
                UPDATE jobs
                SET state = ?, error = ?, worker_id = NULL, lease_expires_at = NULL, updated_at = ?, completed_at = ?
                WHERE job_id = ? AND state = ?
                """,
                (JobState.DEAD_LETTER.value, error_message, ts, ts, job_id, JobState.RUNNING.value),
            )
            if cur.rowcount != 1:
                return
            conn.execute(
                """
                INSERT INTO dead_letter_jobs (
                    dlq_id, job_id, owner_id, prompt, attempts, final_error, payload_json, failed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dlq_id,
                    job_id,
                    job["owner_id"],
                    job["prompt"],
                    attempt,
                    error_message,
                    json.dumps(job.get("context", {}), ensure_ascii=False, default=str),
                    ts,
                ),
            )
        self._db.record_audit(
            "job_dead_lettered",
            "dead_letter",
            owner_id=job["owner_id"],
            request_id=job["trace_id"],
            resource=job_id,
            details={"dlq_id": dlq_id, "attempts": attempt, "error": error_message[:200]},
        )
        self._emit(
            job_id,
            job["owner_id"],
            "job_dead_lettered",
            status="dead_letter",
            payload={"dlq_id": dlq_id, "attempts": attempt, "error": error_message[:200]},
        )

    def start_worker(self, executor: JobExecutorFn) -> None:
        """Recover orphaned RUNNING jobs and start the lightweight background worker thread."""
        with self._lock:
            self.recover_interrupted_jobs()
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._executor = executor
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="ai-os-job-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def stop_worker(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._worker_thread
            self._worker_thread = None
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _worker_loop(self) -> None:
        last_lease_sweep = 0.0
        last_retention_purge = 0.0
        while not self._stop_event.is_set():
            try:
                now = time.time()
                if now - last_lease_sweep >= 5.0:
                    self.reclaim_expired_leases(now=now)
                    last_lease_sweep = now
                if now - last_retention_purge >= 60.0:
                    self._db.purge_expired(now=now)
                    last_retention_purge = now
                if self._executor is not None:
                    processed = self.process_one(self._executor)
                    if processed is not None:
                        continue
            except Exception as exc:
                logger.warning(f"JobQueue worker loop iteration failed: {exc}")
            self._stop_event.wait(self.poll_interval_seconds)

    def stats(self) -> dict[str, int]:
        with self._db.connection() as conn:
            rows = conn.execute("SELECT state, COUNT(*) AS cnt FROM jobs GROUP BY state").fetchall()
            dlq_row = conn.execute("SELECT COUNT(*) AS cnt FROM dead_letter_jobs").fetchone()
        counts = {r["state"]: int(r["cnt"]) for r in rows}
        counts["DLQ_TOTAL"] = int(dlq_row["cnt"]) if dlq_row else 0
        return counts

    @staticmethod
    def _row_to_job(row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "job_id": row["job_id"],
            "owner_id": row["owner_id"],
            "session_id": row["session_id"],
            "trace_id": row["trace_id"],
            "prompt": row["prompt"],
            "context": json.loads(row["context_json"] or "{}"),
            "state": row["state"],
            "attempts": row["attempts"],
            "max_attempts": row["max_attempts"],
            "next_run_at": row["next_run_at"],
            "idempotency_key": row["idempotency_key"] if "idempotency_key" in keys else None,
            "scopes": json.loads(row["scopes_json"] or "[]") if "scopes_json" in keys else [],
            "idempotent": bool(row["idempotent"]) if "idempotent" in keys else True,
            "worker_id": row["worker_id"] if "worker_id" in keys else None,
            "lease_expires_at": row["lease_expires_at"] if "lease_expires_at" in keys else None,
            "task_id": row["task_id"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }


job_queue = JobQueueManager()
