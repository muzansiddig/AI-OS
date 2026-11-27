"""Durable local-first Async Job Queue, Background Worker, Exponential Backoff, and Dead-Letter Queue.

Implements Phase 3 reliability without requiring an external Redis daemon on 16 GB Windows machines,
while keeping a clean queue interface so a Redis/PostgreSQL backend can be plugged in later.
"""

from __future__ import annotations

import json
import random
import threading
import time
import uuid
from enum import Enum
from typing import Any, Callable, Iterable

from app.memory.session import OwnershipError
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


JobExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]


class JobQueueManager:
    """SQLite-backed durable job queue with exponential backoff retries, cancellation, and DLQ."""

    def __init__(
        self,
        database: Database | None = None,
        *,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        poll_interval_seconds: float = 0.25,
    ) -> None:
        self._db = database or default_db
        self.base_backoff_seconds = max(0.01, base_backoff_seconds)
        self.max_backoff_seconds = max(self.base_backoff_seconds, max_backoff_seconds)
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._executor: JobExecutorFn | None = None
        self._lock = threading.Lock()

    def compute_backoff(self, attempt: int, *, use_jitter: bool = False) -> float:
        """Exponential backoff: base * 2^(attempt-1), capped at max_backoff_seconds (optional bounded jitter)."""
        delay = min(self.max_backoff_seconds, self.base_backoff_seconds * (2 ** max(0, attempt - 1)))
        if use_jitter:
            # Bounded +/-15% decorrelation jitter (prevents thundering herd while keeping retry window predictable)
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

        job_id = f"job_{uuid.uuid4().hex[:14]}"
        tid = trace_id or f"tr_{uuid.uuid4().hex[:16]}"
        now = time.time()
        bounded_attempts = max(1, min(int(max_attempts), 5))
        clean_scopes = sorted({str(s).strip() for s in (scopes or []) if str(s).strip()})
        with self._db.connection() as conn:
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
        self._db.record_audit("job_enqueued", "queued", owner_id=owner_id, request_id=tid, resource=job_id)
        rec = self.get_job(owner_id, job_id)  # type: ignore[assignment]
        assert rec is not None
        rec["deduplicated"] = False
        return rec

    def recover_interrupted_jobs(self, now: float | None = None) -> dict[str, list[str]]:
        """Deterministically recover jobs orphaned in RUNNING state after a Gateway crash or restart.

        - Non-idempotent jobs (`idempotent == False`): NEVER blindly re-executed; marked INTERRUPTED_NEEDS_REVIEW.
        - Idempotent jobs with attempts < max_attempts: re-scheduled as RETRY_SCHEDULED immediately.
        - Exhausted attempts: moved cleanly to DEAD_LETTER.
        """
        ts = now if now is not None else time.time()
        requeued: list[str] = []
        dead_lettered: list[str] = []
        needs_review: list[str] = []

        with self._db.connection() as conn:
            orphans = conn.execute(
                "SELECT * FROM jobs WHERE state = ?",
                (JobState.RUNNING.value,),
            ).fetchall()

        for row in orphans:
            job = self._row_to_job(row)
            jid = job["job_id"]
            if not job.get("idempotent", True):
                with self._db.connection() as conn:
                    conn.execute(
                        """
                        UPDATE jobs SET state = ?, error = ?, updated_at = ?
                        WHERE job_id = ? AND state = ?
                        """,
                        (
                            JobState.INTERRUPTED_NEEDS_REVIEW.value,
                            "Non-idempotent job interrupted by restart; manual review required before re-running.",
                            ts,
                            jid,
                            JobState.RUNNING.value,
                        ),
                    )
                self._db.record_audit(
                    "job_recovered_needs_review",
                    "interrupted_needs_review",
                    owner_id=job["owner_id"],
                    request_id=job["trace_id"],
                    resource=jid,
                )
                needs_review.append(jid)
                continue
            if int(job["attempts"]) < int(job["max_attempts"]):
                with self._db.connection() as conn:
                    conn.execute(
                        """
                        UPDATE jobs SET state = ?, error = ?, next_run_at = ?, updated_at = ?
                        WHERE job_id = ? AND state = ?
                        """,
                        (
                            JobState.RETRY_SCHEDULED.value,
                            "Recovered after process restart; re-scheduled for execution.",
                            ts,
                            ts,
                            jid,
                            JobState.RUNNING.value,
                        ),
                    )
                self._db.record_audit(
                    "job_recovered_after_restart",
                    "retry_scheduled",
                    owner_id=job["owner_id"],
                    request_id=job["trace_id"],
                    resource=jid,
                    details={"attempts": job["attempts"], "max_attempts": job["max_attempts"]},
                )
                requeued.append(jid)
            else:
                self._handle_failure(
                    job,
                    "Interrupted by process restart after exhausting maximum attempts.",
                    retryable=False,
                    now=ts,
                )
                dead_lettered.append(jid)

        return {"requeued": requeued, "dead_lettered": dead_lettered, "needs_review": needs_review}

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
        job = self.get_job(owner_id, job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found.")
        if job["state"] in {JobState.COMPLETED.value, JobState.DEAD_LETTER.value, JobState.CANCELLED.value}:
            return job
        now = time.time()
        with self._db.connection() as conn:
            conn.execute(
                "UPDATE jobs SET state = ?, error = ?, updated_at = ?, completed_at = ? WHERE job_id = ?",
                (JobState.CANCELLED.value, "Cancelled by user.", now, now, job_id),
            )
        self._db.record_audit("job_cancelled", "cancelled", owner_id=owner_id, resource=job_id)
        return self.get_job(owner_id, job_id)  # type: ignore[return-value]

    def claim_next_due_job(self, now: float | None = None) -> dict[str, Any] | None:
        """Atomically claim the next QUEUED or RETRY_SCHEDULED job whose next_run_at <= now."""
        ts = now if now is not None else time.time()
        with self._db.connection() as conn:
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
            conn.execute(
                """
                UPDATE jobs SET state = ?, attempts = ?, started_at = COALESCE(started_at, ?), updated_at = ?
                WHERE job_id = ?
                """,
                (JobState.RUNNING.value, new_attempts, ts, ts, row["job_id"]),
            )
            claimed = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (row["job_id"],)).fetchone()
            return self._row_to_job(claimed)

    def process_one(self, executor: JobExecutorFn, now: float | None = None) -> dict[str, Any] | None:
        """Claim and execute a single due job with retry/exponential backoff and DLQ handoff."""
        job = self.claim_next_due_job(now=now)
        if job is None:
            return None

        job_id = job["job_id"]
        owner_id = job["owner_id"]
        attempt = job["attempts"]
        max_attempts = job["max_attempts"]

        try:
            outcome = executor(job)
            # Check if job was cancelled mid-flight
            latest = self.get_job(owner_id, job_id)
            if latest and latest["state"] == JobState.CANCELLED.value:
                return latest

            task_state = str(outcome.get("state", "COMPLETED"))
            retryable = bool(outcome.get("retryable", False))
            if task_state == "WAITING_FOR_APPROVAL":
                self._finish_job(
                    job_id,
                    JobState.WAITING_FOR_APPROVAL,
                    task_id=outcome.get("task_id"),
                    result=outcome,
                )
            elif task_state == "COMPLETED" or outcome.get("success") is True:
                self._finish_job(
                    job_id,
                    JobState.COMPLETED,
                    task_id=outcome.get("task_id"),
                    result=outcome,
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
    ) -> None:
        now = time.time()
        done_ts = now if state in {JobState.COMPLETED, JobState.FAILED, JobState.DEAD_LETTER} else None
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE jobs SET state = ?, task_id = COALESCE(?, task_id),
                    result_json = ?, error = ?, updated_at = ?, completed_at = COALESCE(?, completed_at)
                WHERE job_id = ?
                """,
                (
                    state.value,
                    task_id,
                    json.dumps(result, ensure_ascii=False, default=str) if result is not None else None,
                    error,
                    now,
                    done_ts,
                    job_id,
                ),
            )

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
            with self._db.connection() as conn:
                conn.execute(
                    """
                    UPDATE jobs SET state = ?, error = ?, next_run_at = ?, updated_at = ?
                    WHERE job_id = ?
                    """,
                    (JobState.RETRY_SCHEDULED.value, error_message, ts + delay, ts, job_id),
                )
            self._db.record_audit(
                "job_retry_scheduled",
                "retry_scheduled",
                owner_id=job["owner_id"],
                request_id=job["trace_id"],
                resource=job_id,
                details={"attempt": attempt, "backoff_seconds": delay, "error": error_message[:200]},
            )
            return

        # Exhausted retries or non-retryable failure -> move to Dead-Letter Queue (DLQ)
        dlq_id = f"dlq_{uuid.uuid4().hex[:14]}"
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE jobs SET state = ?, error = ?, updated_at = ?, completed_at = ?
                WHERE job_id = ?
                """,
                (JobState.DEAD_LETTER.value, error_message, ts, ts, job_id),
            )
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
        while not self._stop_event.is_set():
            try:
                if self._executor is not None:
                    processed = self.process_one(self._executor)
                    if processed is not None:
                        continue
            except Exception:
                pass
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
            "idempotency_key": row["idempotency_key"] if "idempotency_key" in row.keys() else None,
            "scopes": json.loads(row["scopes_json"] or "[]") if "scopes_json" in row.keys() else [],
            "idempotent": bool(row["idempotent"]) if "idempotent" in row.keys() else True,
            "task_id": row["task_id"],
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "completed_at": row["completed_at"],
        }


job_queue = JobQueueManager()
