"""Controlled Orchestrator State Machine with SQLite task persistence, DAG execution, approvals, and verification."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from typing import Any, Awaitable, Callable

from app.artifacts.manager import ArtifactManager, artifacts as default_artifacts
from app.config import settings
from app.core.logger import bind_log_context, logger
from app.intelligence.verifier import VerificationEngine
from app.memory.semantic_memory import SemanticMemoryStore, semantic_memory as default_scoped_memory
from app.memory.session import MemoryManager, OwnershipError, memory_manager as default_memory
from app.observability.event_bus import ExecutionEventBus, execution_event_bus as default_event_bus
from app.observability.metrics import metrics, new_run_id, new_span_id, new_trace_id
from app.orchestration.task_planner import (
    ExecutionPlan,
    PlanStep,
    PlanValidationError,
    TaskPlanner,
    task_planner,
)
from app.orchestration.tool_registry import ToolRegistry, tool_registry
from app.routing.intent_engine import (
    IntentCategory,
    IntentEngine,
    RiskLevel,
    RoutingAction,
    intent_engine,
)
from app.security.auth import Principal
from app.security.policy import PolicyEngine, policy_engine
from app.services.client import client as default_http_client
from app.services.dispatcher import Dispatcher, dispatcher as default_dispatcher
from app.storage.database import Database, db as default_db
from app.supervisor.context import RequestContext
from app.workspace import WORKSPACE


class TaskState(str, Enum):
    PENDING = "PENDING"
    PLANNING = "PLANNING"
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


VALID_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.PENDING: {TaskState.PLANNING, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.PLANNING: {TaskState.READY, TaskState.WAITING_FOR_APPROVAL, TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.READY: {TaskState.RUNNING, TaskState.WAITING_FOR_APPROVAL, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.WAITING_FOR_APPROVAL: {TaskState.READY, TaskState.RUNNING, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.RUNNING: {TaskState.VERIFYING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.VERIFYING: {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.COMPLETED: set(),
    TaskState.FAILED: set(),
    TaskState.CANCELLED: set(),
}

SyncStepRunner = Callable[[PlanStep, dict[str, Any]], dict[str, Any]]
AsyncStepRunner = Callable[[PlanStep, dict[str, Any]], Awaitable[dict[str, Any]]]
SyncDirectResponder = Callable[[str, list[dict[str, Any]]], str]


class Orchestrator:
    """Executes user requests through the full AI-OS lifecycle with durable SQLite state."""

    def __init__(
        self,
        *,
        database: Database | None = None,
        memory: MemoryManager | None = None,
        scoped_memory: SemanticMemoryStore | None = None,
        artifact_mgr: ArtifactManager | None = None,
        engine: IntentEngine | None = None,
        planner: TaskPlanner | None = None,
        registry: ToolRegistry | None = None,
        policy: PolicyEngine | None = None,
        disp: Dispatcher | None = None,
        event_bus: ExecutionEventBus | None = None,
        approval_ttl_seconds: float = 900.0,
    ) -> None:
        self._db = database or default_db
        self._memory = memory or default_memory
        if scoped_memory is not None:
            self._scoped_memory = scoped_memory
        elif database is None or database is default_db:
            self._scoped_memory = default_scoped_memory
        else:
            self._scoped_memory = SemanticMemoryStore(database=self._db)
        if event_bus is not None:
            self._event_bus = event_bus
        elif database is None or database is default_db:
            self._event_bus = default_event_bus
        else:
            self._event_bus = ExecutionEventBus(database=self._db)
        self._artifacts = artifact_mgr or default_artifacts
        self._intent_engine = engine or intent_engine
        self._planner = planner or task_planner
        self._tool_registry = registry or tool_registry
        self._policy = policy or policy_engine
        self._dispatcher = disp or default_dispatcher
        self.approval_ttl_seconds = max(1.0, float(approval_ttl_seconds))
        self._cancel_flags: dict[str, threading.Event] = {}
        self._cancel_lock = threading.Lock()

    # --- Fault-Isolated Observability Helpers (Span/Event failure NEVER breaks task execution) ---

    def _safe_record_span(
        self,
        *,
        name: str,
        trace_id: str,
        span_id: str,
        owner_id: str,
        duration_ms: float,
        stage: str = "execution",
        status: str = "ok",
        parent_span_id: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        error: str | None = None,
        attributes: dict[str, Any] | None = None,
        started_at: float | None = None,
        ended_at: float | None = None,
    ) -> None:
        try:
            metrics.record_span(
                name=name,
                trace_id=trace_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
                task_id=task_id,
                run_id=run_id,
                step_id=step_id,
                duration_ms=duration_ms,
                status=status,
                error=error,
                attributes=attributes,
            )
        except Exception as exc:
            logger.debug(f"Failed to record orchestrator metrics span: {exc}")
        try:
            self._db.record_execution_span(
                span_id=span_id,
                trace_id=trace_id,
                parent_span_id=parent_span_id,
                owner_id=owner_id,
                task_id=task_id,
                run_id=run_id,
                step_id=step_id,
                name=name,
                stage=stage,
                status=status,
                duration_ms=duration_ms,
                error=error,
                attributes=attributes,
                started_at=started_at,
                ended_at=ended_at,
            )
        except Exception as exc:
            logger.debug(f"Failed to persist orchestrator execution span: {exc}")

    def _safe_emit_event(
        self,
        *,
        run_id: str,
        owner_id: str,
        stage: str,
        event_type: str,
        status: str = "info",
        task_id: str | None = None,
        trace_id: str | None = None,
        step_id: str | None = None,
        agent_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        try:
            self._event_bus.emit(
                run_id=run_id,
                owner_id=owner_id,
                stage=stage,
                event_type=event_type,
                status=status,
                agent_id=agent_id,
                payload=payload,
                stream_type="run",
                task_id=task_id,
                trace_id=trace_id,
                step_id=step_id,
            )
        except Exception as exc:
            logger.debug(f"Failed to emit orchestrator event: {exc}")

    def _safe_finish_run(
        self,
        *,
        run_id: str,
        task_id: str,
        trace_id: str,
        owner_id: str,
        root_span_id: str,
        parent_span_id: str | None,
        run_t0: float,
        run_started_at: float,
        final_state: TaskState,
        error: str | None = None,
        intent: str | None = None,
    ) -> None:
        ended_at = time.time()
        dur_ms = round((time.monotonic() - run_t0) * 1000.0, 2)
        try:
            self._db.update_task_run(
                run_id,
                status=final_state.value,
                error=error,
                ended_at=ended_at,
            )
        except Exception as exc:
            logger.debug(f"Failed to finish orchestrator run record: {exc}")
        span_status = "ok" if final_state in {TaskState.COMPLETED, TaskState.WAITING_FOR_APPROVAL} else "error"
        self._safe_record_span(
            name="orchestrator.run",
            trace_id=trace_id,
            span_id=root_span_id,
            parent_span_id=parent_span_id,
            owner_id=owner_id,
            task_id=task_id,
            run_id=run_id,
            stage="lifecycle",
            status=span_status,
            duration_ms=dur_ms,
            error=error,
            attributes={"state": final_state.value, "intent": intent or ""},
            started_at=run_started_at,
            ended_at=ended_at,
        )
        event_map = {
            TaskState.COMPLETED: ("run_completed", "completed"),
            TaskState.FAILED: ("run_failed", "failed"),
            TaskState.CANCELLED: ("run_cancelled", "cancelled"),
            TaskState.WAITING_FOR_APPROVAL: ("run_waiting_approval", "waiting_for_approval"),
        }
        ev_type, ev_status = event_map.get(final_state, ("run_completed", final_state.value.lower()))
        self._safe_emit_event(
            run_id=run_id,
            owner_id=owner_id,
            stage="lifecycle",
            event_type=ev_type,
            status=ev_status,
            task_id=task_id,
            trace_id=trace_id,
            payload={"state": final_state.value, "duration_ms": dur_ms, "error": error},
        )
        logger.info(
            "task_run_finished",
            extra={
                "trace_id": trace_id,
                "task_id": task_id,
                "run_id": run_id,
                "fields": {"state": final_state.value, "duration_ms": dur_ms},
            },
        )

    # --- Task Persistence Helpers ---

    def _save_task(
        self,
        *,
        task_id: str,
        owner_id: str,
        session_id: str,
        prompt: str,
        intent: str,
        state: TaskState,
        risk_level: str,
        requires_approval: bool,
        approval_status: str | None,
        plan: dict[str, Any],
        results: dict[str, Any],
        error: str | None = None,
        allow_rerun: bool = False,
    ) -> None:
        now = time.time()
        with self._db.write_transaction() as conn:
            existing = conn.execute("SELECT state, created_at FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, owner_id, session_id, prompt, intent, state, risk_level,
                        requires_approval, approval_status, plan_json, results_json, error,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        owner_id,
                        session_id,
                        prompt,
                        intent,
                        state.value,
                        risk_level,
                        1 if requires_approval else 0,
                        approval_status,
                        json.dumps(plan, ensure_ascii=False, default=str),
                        json.dumps(results, ensure_ascii=False, default=str),
                        error,
                        now,
                        now,
                    ),
                )
            else:
                prev_state = TaskState(existing["state"])
                can_reset_for_rerun = allow_rerun and state == TaskState.PENDING
                if not can_reset_for_rerun and prev_state != state and state not in VALID_TRANSITIONS.get(prev_state, set()):
                    raise RuntimeError(f"Invalid task state transition: {prev_state.value} -> {state.value}")
                conn.execute(
                    """
                    UPDATE tasks SET
                        intent = ?, state = ?, risk_level = ?, requires_approval = ?,
                        approval_status = ?, plan_json = ?, results_json = ?, error = ?, updated_at = ?
                    WHERE task_id = ?
                    """,
                    (
                        intent,
                        state.value,
                        risk_level,
                        1 if requires_approval else 0,
                        approval_status,
                        json.dumps(plan, ensure_ascii=False, default=str),
                        json.dumps(results, ensure_ascii=False, default=str),
                        error,
                        now,
                        task_id,
                    ),
                )

    def get_task(self, owner_id: str, task_id: str) -> dict[str, Any] | None:
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        if row["owner_id"] != owner_id:
            raise OwnershipError("Task belongs to a different principal.")
        return self._row_to_task_dict(row)

    def list_tasks(self, owner_id: str, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        with self._db.connection() as conn:
            if session_id:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE owner_id = ? AND session_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (owner_id, session_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE owner_id = ? ORDER BY updated_at DESC LIMIT ?",
                    (owner_id, limit),
                ).fetchall()
        return [self._row_to_task_dict(r) for r in rows]

    @staticmethod
    def _row_to_task_dict(row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "owner_id": row["owner_id"],
            "session_id": row["session_id"],
            "prompt": row["prompt"],
            "intent": row["intent"],
            "state": row["state"],
            "risk_level": row["risk_level"],
            "requires_approval": bool(row["requires_approval"]),
            "approval_status": row["approval_status"],
            "plan": json.loads(row["plan_json"] or "{}"),
            "results": json.loads(row["results_json"] or "{}"),
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def cancel_task(self, owner_id: str, task_id: str) -> dict[str, Any]:
        task = self.get_task(owner_id, task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        current = TaskState(task["state"])
        if current in {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED}:
            return task
        with self._cancel_lock:
            evt = self._cancel_flags.get(task_id)
            if evt:
                evt.set()
        self._save_task(
            task_id=task_id,
            owner_id=owner_id,
            session_id=task["session_id"],
            prompt=task["prompt"],
            intent=task["intent"],
            state=TaskState.CANCELLED,
            risk_level=task["risk_level"],
            requires_approval=task["requires_approval"],
            approval_status=task["approval_status"],
            plan=task["plan"],
            results=task["results"],
            error="Cancelled by user.",
        )
        # Propagate task cancellation to any non-terminal desktop sessions bound to this task
        try:
            now_ts = time.time()
            with self._db.write_transaction() as conn:
                ds_rows = conn.execute(
                    "SELECT session_id FROM desktop_sessions WHERE task_id = ? AND owner_id = ? AND state NOT IN ('STOPPED', 'APPROVAL_EXPIRED', 'APPROVAL_REVOKED', 'FAILED', 'APP_LIMIT_REACHED')",
                    (task_id, owner_id),
                ).fetchall()
                for dr in ds_rows:
                    dsid = str(dr["session_id"])
                    conn.execute(
                        "UPDATE desktop_sessions SET state = 'STOPPED', stopped_at = COALESCE(stopped_at, ?), stop_reason = 'parent_task_cancelled', lease_version = lease_version + 1, updated_at = ? WHERE session_id = ?",
                        (now_ts, now_ts, dsid),
                    )
                    conn.execute(
                        "UPDATE desktop_permissions SET status = 'revoked', revoked_at = ? WHERE session_id = ? AND status IN ('pending', 'granted')",
                        (now_ts, dsid),
                    )
        except Exception as exc:
            logger.warning(f"Failed to cancel desktop session during task_cancel: {exc}")
        self._db.cancel_active_runs_for_task(task_id, error="Cancelled by user.")
        self._db.record_audit("task_cancel", "cancelled", owner_id=owner_id, resource=task_id)
        return self.get_task(owner_id, task_id) or task

    # --- Action-Bound, Expiring, Atomic-CAS Approval Helpers (AUD-002) ---

    @staticmethod
    def _compute_action_hash(
        *,
        owner_id: str,
        session_id: str,
        prompt: str,
        plan: ExecutionPlan,
    ) -> str:
        """Compute deterministic SHA-256 integrity hash binding an approval to exact proposed actions."""
        canonical = {
            "owner_id": owner_id,
            "session_id": session_id,
            "prompt": prompt,
            "intent": plan.intent.value,
            "risk_level": plan.risk_level.value,
            "steps": [
                {
                    "step_id": s.step_id,
                    "assigned_agent_or_tool": s.assigned_agent_or_tool,
                    "required_capabilities": list(s.required_capabilities),
                    "dependencies": list(s.dependencies),
                    "risk_level": s.risk_level.value,
                    "objective": s.objective,
                }
                for s in plan.steps
            ],
        }
        raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _create_approval_record(
        self,
        *,
        task_id: str,
        owner_id: str,
        session_id: str,
        prompt: str,
        plan: ExecutionPlan,
        action_name: str,
        capability: str,
        reason: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        approval_id = f"apr_{uuid.uuid4().hex[:14]}"
        params_hash = self._compute_action_hash(
            owner_id=owner_id,
            session_id=session_id,
            prompt=prompt,
            plan=plan,
        )
        expires_at = ts + self.approval_ttl_seconds
        plan_json = json.dumps(plan.model_dump(mode="json"), ensure_ascii=False, default=str)
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO approvals (
                    approval_id, task_id, owner_id, session_id, action_name, capability,
                    params_hash, plan_json, risk_level, status, reason, expires_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    approval_id,
                    task_id,
                    owner_id,
                    session_id,
                    action_name,
                    capability,
                    params_hash,
                    plan_json,
                    plan.risk_level.value,
                    reason[:500],
                    expires_at,
                    ts,
                    ts,
                ),
            )
        return {
            "approval_id": approval_id,
            "task_id": task_id,
            "params_hash": params_hash,
            "expires_at": expires_at,
        }

    def get_approval(self, owner_id: str, task_id: str) -> dict[str, Any] | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM approvals WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        if row["owner_id"] != owner_id:
            raise OwnershipError("Approval belongs to a different principal.")
        return dict(row)

    def _consume_or_reject_approval(
        self,
        *,
        principal: Principal,
        task_id: str,
        decision: str,
        request_id: str | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], ExecutionPlan | None]:
        """Atomically verify ownership, expiration, parameter hash, and transition WAITING_FOR_APPROVAL."""
        ts = now if now is not None else time.time()
        expired_error: str | None = None
        tampered_error: str | None = None
        audit_entry: tuple[str, str, dict[str, Any]] | None = None
        frozen_plan: ExecutionPlan | None = None

        with self._db.write_transaction() as conn:
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise KeyError(f"Task '{task_id}' not found.")
            if task_row["owner_id"] != principal.owner_id:
                raise OwnershipError("Task belongs to a different principal.")
            if task_row["state"] != TaskState.WAITING_FOR_APPROVAL.value:
                raise ValueError(
                    f"Task '{task_id}' is not waiting for approval (state={task_row['state']})."
                )

            apr_row = conn.execute(
                "SELECT * FROM approvals WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()

            if apr_row is not None:
                if apr_row["status"] != "pending":
                    raise ValueError(
                        f"Approval '{apr_row['approval_id']}' is no longer pending (status={apr_row['status']})."
                    )
                if float(apr_row["expires_at"]) <= ts:
                    conn.execute(
                        "UPDATE approvals SET status = 'expired', updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                        (ts, apr_row["approval_id"]),
                    )
                    conn.execute(
                        """
                        UPDATE tasks SET state = ?, approval_status = 'expired', error = ?, updated_at = ?
                        WHERE task_id = ? AND state = ?
                        """,
                        (TaskState.CANCELLED.value, "Approval expired before decision.", ts, task_id, TaskState.WAITING_FOR_APPROVAL.value),
                    )
                    expired_error = f"Approval '{apr_row['approval_id']}' has expired."
                    audit_entry = ("task_approval_expired", "expired", {"approval_id": apr_row["approval_id"]})
                else:
                    frozen_plan = ExecutionPlan.model_validate_json(apr_row["plan_json"])
                    recomputed_hash = self._compute_action_hash(
                        owner_id=task_row["owner_id"],
                        session_id=task_row["session_id"],
                        prompt=task_row["prompt"],
                        plan=frozen_plan,
                    )
                    if not hmac.compare_digest(recomputed_hash, str(apr_row["params_hash"])):
                        conn.execute(
                            "UPDATE approvals SET status = 'invalidated', updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                            (ts, apr_row["approval_id"]),
                        )
                        conn.execute(
                            """
                            UPDATE tasks SET state = ?, approval_status = 'invalidated', error = ?, updated_at = ?
                            WHERE task_id = ? AND state = ?
                            """,
                            (
                                TaskState.CANCELLED.value,
                                "Approval invalidated due to action/parameter tampering.",
                                ts,
                                task_id,
                                TaskState.WAITING_FOR_APPROVAL.value,
                            ),
                        )
                        tampered_error = (
                            f"Approval '{apr_row['approval_id']}' invalidated: action parameters changed since request."
                        )
                        audit_entry = ("task_approval_invalidated", "invalidated", {"approval_id": apr_row["approval_id"]})

            if expired_error is None and tampered_error is None:
                if decision == "reject":
                    if apr_row is not None:
                        cur_a = conn.execute(
                            """
                            UPDATE approvals SET status = 'rejected', decided_at = ?, decided_by = ?, updated_at = ?
                            WHERE approval_id = ? AND status = 'pending'
                            """,
                            (ts, principal.owner_id, ts, apr_row["approval_id"]),
                        )
                        if cur_a.rowcount != 1:
                            raise ValueError("Approval was already decided concurrently.")
                    cur_t = conn.execute(
                        """
                        UPDATE tasks SET state = ?, approval_status = 'rejected', error = ?, updated_at = ?
                        WHERE task_id = ? AND state = ?
                        """,
                        (TaskState.CANCELLED.value, "Rejected by user.", ts, task_id, TaskState.WAITING_FOR_APPROVAL.value),
                    )
                    if cur_t.rowcount != 1:
                        raise ValueError(f"Task '{task_id}' was already decided concurrently.")
                    audit_entry = (
                        "task_approval",
                        "rejected",
                        {"approval_id": apr_row["approval_id"] if apr_row is not None else None},
                    )
                else:
                    if apr_row is not None:
                        cur_a = conn.execute(
                            """
                            UPDATE approvals SET status = 'consumed', decided_at = ?, decided_by = ?, updated_at = ?
                            WHERE approval_id = ? AND status = 'pending'
                            """,
                            (ts, principal.owner_id, ts, apr_row["approval_id"]),
                        )
                        if cur_a.rowcount != 1:
                            raise ValueError("Approval was already consumed concurrently.")
                    cur_t = conn.execute(
                        """
                        UPDATE tasks SET state = ?, approval_status = 'approved', updated_at = ?
                        WHERE task_id = ? AND state = ?
                        """,
                        (TaskState.READY.value, ts, task_id, TaskState.WAITING_FOR_APPROVAL.value),
                    )
                    if cur_t.rowcount != 1:
                        raise ValueError(f"Task '{task_id}' was already approved or modified concurrently.")
                    audit_entry = (
                        "task_approval",
                        "approved",
                        {"approval_id": apr_row["approval_id"] if apr_row is not None else None},
                    )

            updated_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            updated_task = self._row_to_task_dict(updated_row)

        if audit_entry is not None:
            self._db.record_audit(
                audit_entry[0],
                audit_entry[1],
                owner_id=principal.owner_id,
                request_id=request_id,
                resource=task_id,
                details=audit_entry[2],
            )
        if expired_error:
            raise ValueError(expired_error)
        if tampered_error:
            raise ValueError(tampered_error)
        return updated_task, frozen_plan

    # --- Shared Deduplicated Planning, Policy, Payload & Verification Helpers (AUD-007, AUD-015) ---

    @staticmethod
    def _infer_step_action(step: PlanStep) -> str:
        svc = step.assigned_agent_or_tool
        if svc == "browser_use":
            return "browse"
        if svc == "open_interpreter":
            return "execute" if step.risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL} else "analyze"
        if svc == "openhands":
            return "write"
        if svc in {"autogpt", "crewai"}:
            return "plan"
        return "dispatch"

    def _scope_denied_response(self, principal: Principal, req_id: str, session_id: str | None) -> dict[str, Any]:
        self._db.record_audit(
            "orchestrator_scope_denied",
            "forbidden_scope",
            owner_id=principal.owner_id,
            request_id=req_id,
            resource="chat",
            details={"scopes": sorted(principal.scopes)},
        )
        return {
            "request_id": req_id,
            "task_id": None,
            "session_id": session_id,
            "state": TaskState.FAILED.value,
            "success": False,
            "retryable": False,
            "error": "forbidden_scope: Principal lacks required 'chat' scope.",
            "response": "Access denied: missing required 'chat' scope.",
            "results": {},
        }

    def _initialize_request_context(
        self,
        *,
        principal: Principal,
        prompt: str,
        session_id: str | None,
        request_context: dict[str, Any] | None,
        req_id: str,
        use_persistent_memory: bool,
        task_id: str,
        run_id: str,
        trace_id: str,
        approval_granted: bool,
        allow_rerun: bool = False,
        run_started_at: float | None = None,
    ) -> tuple[str, list[dict[str, Any]], RequestContext]:
        sid = self._memory.ensure_session(principal.owner_id, session_id, title=prompt[:60])
        history = self._memory.get_history(principal.owner_id, sid)
        user_mem: list[dict[str, Any]] = []
        if use_persistent_memory:
            user_mem.extend(self._memory.get_user_memory(principal.owner_id))
            scoped_hits = self._scoped_memory.search(
                owner_id=principal.owner_id,
                query=prompt,
                top_k=5,
            )
            for hit in scoped_hits:
                user_mem.append(
                    {
                        "key": f"{hit['namespace']}:{hit['key']}",
                        "value": hit["content"],
                        "source": "scoped_memory",
                        "memory_id": hit["memory_id"],
                        "namespace": hit["namespace"],
                        "score": hit.get("score"),
                        "trusted": False,  # Strictly untrusted informational data
                    }
                )
        ctx = RequestContext(
            request_id=req_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            request_data=request_context or {},
            session_history=history,
            user_memory=user_mem,
        )
        if not approval_granted:
            self._memory.add_message(principal.owner_id, sid, "user", {"prompt": prompt, "request_id": req_id})
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent="pending", state=TaskState.PENDING, risk_level="low",
                requires_approval=False, approval_status=None, plan={}, results={},
                allow_rerun=allow_rerun,
            )
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent="planning", state=TaskState.PLANNING, risk_level="low",
                requires_approval=False, approval_status=None, plan={}, results={},
            )
        self._db.create_task_run(
            run_id=run_id,
            task_id=task_id,
            owner_id=principal.owner_id,
            session_id=sid,
            trace_id=trace_id,
            status=TaskState.RUNNING.value,
            started_at=run_started_at,
        )
        self._safe_emit_event(
            run_id=run_id,
            owner_id=principal.owner_id,
            stage="lifecycle",
            event_type="run_started",
            status="running",
            task_id=task_id,
            trace_id=trace_id,
            payload={"session_id": sid, "rerun": allow_rerun},
        )
        logger.info(
            "task_run_started",
            extra={
                "request_id": req_id,
                "trace_id": trace_id,
                "task_id": task_id,
                "run_id": run_id,
                "fields": {"session_id": sid, "rerun": allow_rerun},
            },
        )
        return sid, history, ctx

    def _finalize_bypass_response(
        self,
        *,
        principal: Principal,
        req_id: str,
        task_id: str,
        run_id: str,
        trace_id: str,
        root_span_id: str,
        parent_span_id: str | None,
        run_t0: float,
        run_started_at: float,
        sid: str,
        prompt: str,
        plan: ExecutionPlan,
        reply_text: str,
        approval_granted: bool,
        ctx: RequestContext,
    ) -> dict[str, Any]:
        final_state = TaskState.WAITING_FOR_APPROVAL if plan.requires_approval and not approval_granted else TaskState.COMPLETED
        self._save_task(
            task_id=task_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            intent=plan.intent.value,
            state=final_state,
            risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval,
            approval_status="pending" if final_state == TaskState.WAITING_FOR_APPROVAL else ("approved" if approval_granted else None),
            plan=plan.model_dump(mode="json"),
            results={},
        )
        apr_rec = (
            self._create_approval_record(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                plan=plan,
                action_name=plan.intent.value,
                capability="direct_review",
                reason=plan.reason or "Explicit approval required.",
            )
            if final_state == TaskState.WAITING_FOR_APPROVAL
            else None
        )
        self._memory.add_message(
            principal.owner_id,
            sid,
            "assistant",
            {"task_id": task_id, "run_id": run_id, "trace_id": trace_id, "response": reply_text, "intent": plan.intent.value},
        )
        self._safe_finish_run(
            run_id=run_id,
            task_id=task_id,
            trace_id=trace_id,
            owner_id=principal.owner_id,
            root_span_id=root_span_id,
            parent_span_id=parent_span_id,
            run_t0=run_t0,
            run_started_at=run_started_at,
            final_state=final_state,
            intent=plan.intent.value,
        )
        return self._build_response(
            req_id,
            task_id,
            sid,
            final_state,
            prompt,
            plan,
            [],
            {},
            reply_text,
            ctx,
            run_id=run_id,
            trace_id=trace_id,
            approval_id=apr_rec["approval_id"] if apr_rec else None,
            approval_expires_at=apr_rec["expires_at"] if apr_rec else None,
        )

    def _validate_plan_and_policies(
        self,
        *,
        principal: Principal,
        req_id: str,
        task_id: str,
        run_id: str,
        trace_id: str,
        root_span_id: str,
        parent_span_id: str | None,
        run_t0: float,
        run_started_at: float,
        sid: str,
        prompt: str,
        plan: ExecutionPlan,
        approval_granted: bool,
        ctx: RequestContext,
    ) -> dict[str, Any] | None:
        """Validate DAG invariants/budgets and contextual ALLOW/ASK/DENY policy on every planned step."""
        try:
            self._planner.validate_plan(plan.steps, principal=principal)
        except PlanValidationError as exc:
            reason = str(exc)
            self._save_task(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                intent=plan.intent.value,
                state=TaskState.FAILED,
                risk_level=plan.risk_level.value,
                requires_approval=False,
                approval_status="plan_invalid",
                plan=plan.model_dump(mode="json"),
                results={},
                error=reason,
            )
            self._safe_finish_run(
                run_id=run_id,
                task_id=task_id,
                trace_id=trace_id,
                owner_id=principal.owner_id,
                root_span_id=root_span_id,
                parent_span_id=parent_span_id,
                run_t0=run_t0,
                run_started_at=run_started_at,
                final_state=TaskState.FAILED,
                error=reason,
                intent=plan.intent.value,
            )
            return self._build_response(
                req_id, task_id, sid, TaskState.FAILED, prompt, plan,
                [self._step_summary(s, TaskState.FAILED.value, error=reason) for s in plan.steps],
                {}, f"Execution plan rejected: {reason}", ctx,
                run_id=run_id,
                trace_id=trace_id,
            )

        for step in plan.steps:
            svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
            args = {"prompt": prompt, "workspace": svc_cfg["workspace"] if svc_cfg else None}
            self._tool_registry.validate_arguments(step.assigned_agent_or_tool, args)
            primary_cap = (
                step.required_capabilities[0]
                if step.required_capabilities
                else step.assigned_agent_or_tool
            )
            pol = self._policy.evaluate_tool_call(
                principal=principal,
                tool_name=step.assigned_agent_or_tool,
                required_scope="chat",
                risk_level=step.risk_level,
                arguments=args,
                approval_granted=approval_granted,
                request_id=req_id,
                session_id=sid,
                service=step.assigned_agent_or_tool,
                capability=primary_cap,
                resource=args.get("workspace"),
                action=self._infer_step_action(step),
            )
            if not pol.allowed:
                if pol.requires_approval:
                    self._save_task(
                        task_id=task_id,
                        owner_id=principal.owner_id,
                        session_id=sid,
                        prompt=prompt,
                        intent=plan.intent.value,
                        state=TaskState.WAITING_FOR_APPROVAL,
                        risk_level=plan.risk_level.value,
                        requires_approval=True,
                        approval_status="pending",
                        plan=plan.model_dump(mode="json"),
                        results={},
                    )
                    apr_rec = self._create_approval_record(
                        task_id=task_id,
                        owner_id=principal.owner_id,
                        session_id=sid,
                        prompt=prompt,
                        plan=plan,
                        action_name=step.assigned_agent_or_tool,
                        capability=",".join(step.required_capabilities),
                        reason=pol.reason,
                    )
                    msg = f"Approval required before executing '{step.assigned_agent_or_tool}': {pol.reason}"
                    self._safe_finish_run(
                        run_id=run_id,
                        task_id=task_id,
                        trace_id=trace_id,
                        owner_id=principal.owner_id,
                        root_span_id=root_span_id,
                        parent_span_id=parent_span_id,
                        run_t0=run_t0,
                        run_started_at=run_started_at,
                        final_state=TaskState.WAITING_FOR_APPROVAL,
                        intent=plan.intent.value,
                    )
                    return self._build_response(
                        req_id, task_id, sid, TaskState.WAITING_FOR_APPROVAL, prompt, plan,
                        [self._step_summary(s, TaskState.WAITING_FOR_APPROVAL.value) for s in plan.steps],
                        {}, msg, ctx,
                        run_id=run_id,
                        trace_id=trace_id,
                        approval_id=apr_rec["approval_id"],
                        approval_expires_at=apr_rec["expires_at"],
                    )
                self._save_task(
                    task_id=task_id,
                    owner_id=principal.owner_id,
                    session_id=sid,
                    prompt=prompt,
                    intent=plan.intent.value,
                    state=TaskState.FAILED,
                    risk_level=plan.risk_level.value,
                    requires_approval=False,
                    approval_status="denied_by_policy",
                    plan=plan.model_dump(mode="json"),
                    results={},
                    error=pol.reason,
                )
                self._safe_finish_run(
                    run_id=run_id,
                    task_id=task_id,
                    trace_id=trace_id,
                    owner_id=principal.owner_id,
                    root_span_id=root_span_id,
                    parent_span_id=parent_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    final_state=TaskState.FAILED,
                    error=pol.reason,
                    intent=plan.intent.value,
                )
                return self._build_response(
                    req_id, task_id, sid, TaskState.FAILED, prompt, plan,
                    [self._step_summary(s, TaskState.FAILED.value, error=pol.reason) for s in plan.steps],
                    {}, f"Blocked by security policy: {pol.reason}", ctx,
                    run_id=run_id,
                    trace_id=trace_id,
                )

        # Transition READY -> RUNNING
        self._save_task(
            task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
            intent=plan.intent.value, state=TaskState.READY, risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
            plan=plan.model_dump(mode="json"), results={},
        )
        self._save_task(
            task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
            intent=plan.intent.value, state=TaskState.RUNNING, risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
            plan=plan.model_dump(mode="json"), results={},
        )
        return None

    def _build_step_payload(
        self,
        *,
        task_id: str,
        step: PlanStep,
        prompt: str,
        sid: str,
        ctx: RequestContext,
        results_by_service: dict[str, dict[str, Any]],
        approval_granted: bool,
    ) -> dict[str, Any]:
        svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
        return {
            "task_id": f"{task_id}:{step.step_id}",
            "prompt": prompt,
            "session_id": sid,
            "context": ctx.to_agent_payload_context(),
            "artifacts": ctx.artifacts,
            "workspace": svc_cfg["workspace"] if svc_cfg else None,
            "previous_results": {k: results_by_service[k] for k in results_by_service},
            "approved": approval_granted,
        }

    def _is_task_cancelled_in_db(self, task_id: str) -> bool:
        with self._db.connection() as conn:
            row = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return row is not None and row["state"] == TaskState.CANCELLED.value

    def _save_task_respecting_cancel(
        self,
        *,
        task_id: str,
        owner_id: str,
        session_id: str,
        prompt: str,
        intent: str,
        state: TaskState,
        risk_level: str,
        requires_approval: bool,
        approval_status: str | None,
        plan: dict[str, Any],
        results: dict[str, Any],
        error: str | None = None,
    ) -> TaskState:
        """Atomically persist task state while guaranteeing a late result NEVER overwrites CANCELLED."""
        now = time.time()
        with self._db.write_transaction() as conn:
            existing = conn.execute("SELECT state FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if existing is not None and existing["state"] == TaskState.CANCELLED.value:
                return TaskState.CANCELLED
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, owner_id, session_id, prompt, intent, state, risk_level,
                        requires_approval, approval_status, plan_json, results_json, error,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        owner_id,
                        session_id,
                        prompt,
                        intent,
                        state.value,
                        risk_level,
                        1 if requires_approval else 0,
                        approval_status,
                        json.dumps(plan, ensure_ascii=False, default=str),
                        json.dumps(results, ensure_ascii=False, default=str),
                        error,
                        now,
                        now,
                    ),
                )
            else:
                prev_state = TaskState(existing["state"])
                if prev_state != state and state not in VALID_TRANSITIONS.get(prev_state, set()):
                    raise RuntimeError(f"Invalid task state transition: {prev_state.value} -> {state.value}")
                conn.execute(
                    """
                    UPDATE tasks SET
                        intent = ?, state = ?, risk_level = ?, requires_approval = ?,
                        approval_status = ?, plan_json = ?, results_json = ?, error = ?, updated_at = ?
                    WHERE task_id = ? AND state != ?
                    """,
                    (
                        intent,
                        state.value,
                        risk_level,
                        1 if requires_approval else 0,
                        approval_status,
                        json.dumps(plan, ensure_ascii=False, default=str),
                        json.dumps(results, ensure_ascii=False, default=str),
                        error,
                        now,
                        task_id,
                        TaskState.CANCELLED.value,
                    ),
                )
            return state

    def _verify_and_finalize(
        self,
        *,
        principal: Principal,
        req_id: str,
        task_id: str,
        run_id: str,
        trace_id: str,
        root_span_id: str,
        parent_span_id: str | None,
        run_t0: float,
        run_started_at: float,
        sid: str,
        prompt: str,
        plan: ExecutionPlan,
        approval_granted: bool,
        cancelled_any: bool,
        timed_out_any: bool,
        failed_any: bool,
        step_summaries: dict[str, dict[str, Any]],
        results_by_service: dict[str, dict[str, Any]],
        ctx: RequestContext,
    ) -> dict[str, Any]:
        if cancelled_any or self._is_task_cancelled_in_db(task_id):
            cancelled_any = True
            final_state = TaskState.CANCELLED
            final_text = "Task was cancelled."
        elif timed_out_any:
            final_state = TaskState.FAILED
            final_text = f"Task exceeded overall execution timeout budget ({plan.budget_timeout_seconds}s)."
        elif failed_any:
            final_state = TaskState.FAILED
            final_text = self._synthesize_failure_text(results_by_service)
        else:
            ver_t0 = time.monotonic()
            ver_started_at = time.time()
            ver_span_id = new_span_id()
            persisted_ver = self._save_task_respecting_cancel(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent=plan.intent.value, state=TaskState.VERIFYING, risk_level=plan.risk_level.value,
                requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
                plan=plan.model_dump(mode="json"), results=results_by_service,
            )
            if persisted_ver == TaskState.CANCELLED:
                cancelled_any = True
                final_state = TaskState.CANCELLED
                final_text = "Task was cancelled."
            else:
                defects: list[str] = []
                for s in plan.steps:
                    report = VerificationEngine.verify_step_outcome(
                        step_id=s.step_id,
                        service_name=s.assigned_agent_or_tool,
                        result=results_by_service.get(s.assigned_agent_or_tool),
                        workspace_root=WORKSPACE,
                    )
                    if not report.independently_verified:
                        defects.extend(report.defects)
                        if s.step_id in step_summaries:
                            step_summaries[s.step_id]["verified"] = False
                            step_summaries[s.step_id]["error"] = "; ".join(report.defects)
                ver_dur_ms = round((time.monotonic() - ver_t0) * 1000.0, 2)
                ver_ended_at = time.time()
                if not defects:
                    final_state = TaskState.COMPLETED
                    final_text = self._synthesize_success_text(plan, results_by_service)
                    self._safe_record_span(
                        name="orchestrator.verification",
                        trace_id=trace_id,
                        span_id=ver_span_id,
                        parent_span_id=root_span_id,
                        owner_id=principal.owner_id,
                        task_id=task_id,
                        run_id=run_id,
                        stage="verification",
                        status="ok",
                        duration_ms=ver_dur_ms,
                        attributes={"verified_steps": len(plan.steps)},
                        started_at=ver_started_at,
                        ended_at=ver_ended_at,
                    )
                    self._safe_emit_event(
                        run_id=run_id,
                        owner_id=principal.owner_id,
                        stage="verification",
                        event_type="verification_completed",
                        status="completed",
                        task_id=task_id,
                        trace_id=trace_id,
                        payload={"verified_steps": len(plan.steps), "duration_ms": ver_dur_ms},
                    )
                else:
                    final_state = TaskState.FAILED
                    final_text = "Result verification failed: " + "; ".join(defects)
                    self._safe_record_span(
                        name="orchestrator.verification",
                        trace_id=trace_id,
                        span_id=ver_span_id,
                        parent_span_id=root_span_id,
                        owner_id=principal.owner_id,
                        task_id=task_id,
                        run_id=run_id,
                        stage="verification",
                        status="error",
                        duration_ms=ver_dur_ms,
                        error="; ".join(defects),
                        attributes={"defect_count": len(defects)},
                        started_at=ver_started_at,
                        ended_at=ver_ended_at,
                    )
                    self._safe_emit_event(
                        run_id=run_id,
                        owner_id=principal.owner_id,
                        stage="verification",
                        event_type="verification_failed",
                        status="failed",
                        task_id=task_id,
                        trace_id=trace_id,
                        payload={"defects": defects, "duration_ms": ver_dur_ms},
                    )

        run_error = None if final_state == TaskState.COMPLETED else final_text
        persisted_final = self._save_task_respecting_cancel(
            task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
            intent=plan.intent.value, state=final_state, risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
            plan=plan.model_dump(mode="json"), results=results_by_service,
            error=run_error,
        )
        if persisted_final == TaskState.CANCELLED:
            final_state = TaskState.CANCELLED
            final_text = "Task was cancelled."
            run_error = final_text
            cancelled_any = True
        unrun_state = TaskState.CANCELLED.value if (cancelled_any or timed_out_any) else TaskState.PENDING.value
        ordered_summaries = [
            step_summaries.get(s.step_id, self._step_summary(s, unrun_state))
            for s in plan.steps
        ]
        self._memory.add_message(
            principal.owner_id,
            sid,
            "assistant",
            {
                "task_id": task_id,
                "run_id": run_id,
                "trace_id": trace_id,
                "state": final_state.value,
                "response": final_text,
                "intent": plan.intent.value,
            },
        )
        self._safe_finish_run(
            run_id=run_id,
            task_id=task_id,
            trace_id=trace_id,
            owner_id=principal.owner_id,
            root_span_id=root_span_id,
            parent_span_id=parent_span_id,
            run_t0=run_t0,
            run_started_at=run_started_at,
            final_state=final_state,
            error=run_error,
            intent=plan.intent.value,
        )
        return self._build_response(
            req_id,
            task_id,
            sid,
            final_state,
            prompt,
            plan,
            ordered_summaries,
            results_by_service,
            final_text,
            ctx,
            run_id=run_id,
            trace_id=trace_id,
        )

    # --- Synchronous Orchestration (Deterministic for Tests & Sync Workers) ---

    def execute_sync(
        self,
        *,
        principal: Principal,
        prompt: str,
        session_id: str | None = None,
        request_context: dict[str, Any] | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        task_id: str | None = None,
        rerun: bool = False,
        use_persistent_memory: bool = False,
        step_runner: SyncStepRunner | None = None,
        direct_responder: SyncDirectResponder | None = None,
        approved_task_id: str | None = None,
        approved_plan: ExecutionPlan | None = None,
        task_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        if not principal.has_scope("chat"):
            return self._scope_denied_response(principal, req_id, session_id)

        eff_task_id = approved_task_id or task_id or f"task_{uuid.uuid4().hex[:12]}"
        run_id = new_run_id()
        eff_trace_id = (trace_id or "").strip() or new_trace_id()
        root_span_id = new_span_id()
        run_t0 = time.monotonic()
        run_started_at = time.time()
        approval_granted = approved_task_id is not None

        with bind_log_context(
            request_id=req_id,
            trace_id=eff_trace_id,
            task_id=eff_task_id,
            run_id=run_id,
        ):
            sid, history, ctx = self._initialize_request_context(
                principal=principal,
                prompt=prompt,
                session_id=session_id,
                request_context=request_context,
                req_id=req_id,
                use_persistent_memory=use_persistent_memory,
                task_id=eff_task_id,
                run_id=run_id,
                trace_id=eff_trace_id,
                approval_granted=approval_granted,
                allow_rerun=rerun,
                run_started_at=run_started_at,
            )

            plan_t0 = time.monotonic()
            plan_started_at = time.time()
            plan_span_id = new_span_id()
            if approved_plan is not None:
                plan = approved_plan
                decision_lang = "en"
            else:
                decision = self._intent_engine.classify(prompt, session_history=history)
                plan = self._planner.build_plan(prompt, decision, principal=principal)
                decision_lang = decision.language
            if task_timeout_seconds is not None:
                plan = plan.model_copy(update={"budget_timeout_seconds": max(0.05, float(task_timeout_seconds))})
            ctx.intent = plan.intent.value
            plan_dur_ms = round((time.monotonic() - plan_t0) * 1000.0, 2)
            self._safe_record_span(
                name="orchestrator.planning",
                trace_id=eff_trace_id,
                span_id=plan_span_id,
                parent_span_id=root_span_id,
                owner_id=principal.owner_id,
                task_id=eff_task_id,
                run_id=run_id,
                stage="planning",
                status="ok",
                duration_ms=plan_dur_ms,
                attributes={"intent": plan.intent.value, "step_count": len(plan.steps), "action": plan.action.value},
                started_at=plan_started_at,
                ended_at=time.time(),
            )
            self._safe_emit_event(
                run_id=run_id,
                owner_id=principal.owner_id,
                stage="planning",
                event_type="plan_created",
                status="planned",
                task_id=eff_task_id,
                trace_id=eff_trace_id,
                payload={"intent": plan.intent.value, "step_count": len(plan.steps), "duration_ms": plan_dur_ms},
            )

            # Fast-path: Direct conversation / clarification / safe fallback (NO tools/agents!)
            if plan.bypass_planning:
                if plan.action == RoutingAction.DIRECT_REPLY:
                    reply_text = (
                        direct_responder(prompt, history)
                        if direct_responder
                        else self._offline_direct_reply(prompt, decision_lang)
                    )
                else:
                    reply_text = plan.clarification_question or "Please clarify your request; no tools were executed."
                return self._finalize_bypass_response(
                    principal=principal,
                    req_id=req_id,
                    task_id=eff_task_id,
                    run_id=run_id,
                    trace_id=eff_trace_id,
                    root_span_id=root_span_id,
                    parent_span_id=parent_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    sid=sid,
                    prompt=prompt,
                    plan=plan,
                    reply_text=reply_text,
                    approval_granted=approval_granted,
                    ctx=ctx,
                )

            early = self._validate_plan_and_policies(
                principal=principal,
                req_id=req_id,
                task_id=eff_task_id,
                run_id=run_id,
                trace_id=eff_trace_id,
                root_span_id=root_span_id,
                parent_span_id=parent_span_id,
                run_t0=run_t0,
                run_started_at=run_started_at,
                sid=sid,
                prompt=prompt,
                plan=plan,
                approval_granted=approval_granted,
                ctx=ctx,
            )
            if early is not None:
                return early

            cancel_evt = threading.Event()
            with self._cancel_lock:
                self._cancel_flags[eff_task_id] = cancel_evt

            step_summaries: dict[str, dict[str, Any]] = {}
            results_by_service: dict[str, dict[str, Any]] = {}
            completed_ids: set[str] = set()
            failed_any = False
            cancelled_any = False
            timed_out_any = False
            budget_s = min(plan.budget_timeout_seconds, settings.max_task_timeout_seconds)
            deadline = time.monotonic() + budget_s
            max_workers = max(1, settings.max_concurrent_steps)

            try:
                remaining = list(plan.steps)
                while remaining:
                    if cancel_evt.is_set():
                        cancelled_any = True
                        break
                    if time.monotonic() >= deadline:
                        timed_out_any = True
                        cancel_evt.set()
                        break

                    ready_batch = [s for s in remaining if all(dep in completed_ids for dep in s.dependencies)]
                    if not ready_batch:
                        failed_any = True
                        break

                    def _run_one(step: PlanStep) -> tuple[PlanStep, dict[str, Any], float, int]:
                        with bind_log_context(
                            request_id=req_id,
                            trace_id=eff_trace_id,
                            task_id=eff_task_id,
                            run_id=run_id,
                        ):
                            t0 = time.monotonic()
                            step_started_at = time.time()
                            step_span_id = new_span_id()
                            payload = self._build_step_payload(
                                task_id=eff_task_id,
                                step=step,
                                prompt=prompt,
                                sid=sid,
                                ctx=ctx,
                                results_by_service=results_by_service,
                                approval_granted=approval_granted,
                            )
                            self._safe_emit_event(
                                run_id=run_id,
                                owner_id=principal.owner_id,
                                stage="execution",
                                event_type="step_started",
                                status="running",
                                task_id=eff_task_id,
                                trace_id=eff_trace_id,
                                step_id=step.step_id,
                                agent_id=step.assigned_agent_or_tool,
                                payload={"service": step.assigned_agent_or_tool},
                            )
                            if step.assigned_agent_or_tool == "browser_use":
                                self._safe_emit_event(
                                    run_id=run_id,
                                    owner_id=principal.owner_id,
                                    stage="execution",
                                    event_type="web_search_started",
                                    status="running",
                                    task_id=eff_task_id,
                                    trace_id=eff_trace_id,
                                    step_id=step.step_id,
                                    agent_id="browser_use",
                                    payload={"service": "browser_use"},
                                )
                            attempts = 1 + (step.max_retries if step.idempotent else 0)
                            attempts_used = 0
                            last_res: dict[str, Any] = {"success": False, "error": "no_runner", "message": "No step runner configured."}
                            for attempt_num in range(1, attempts + 1):
                                if cancel_evt.is_set():
                                    last_res = {"success": False, "status_code": 499, "error": "cancelled", "message": "Cancelled"}
                                    break
                                if time.monotonic() >= deadline:
                                    last_res = {"success": False, "status_code": 504, "error": "task_timeout", "message": "Task timeout budget exceeded."}
                                    break
                                attempts_used = attempt_num
                                if attempt_num > 1:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="step_retry",
                                        status="retrying",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id=step.assigned_agent_or_tool,
                                        payload={"attempt": attempt_num, "max_attempts": attempts},
                                    )
                                att_t0 = time.monotonic()
                                att_started = time.time()
                                att_span_id = new_span_id()
                                if step_runner is not None:
                                    last_res = step_runner(step, payload)
                                att_dur = round((time.monotonic() - att_t0) * 1000.0, 2)
                                att_ok = bool(last_res.get("success"))
                                self._safe_record_span(
                                    name=f"step_attempt.{step.assigned_agent_or_tool}",
                                    trace_id=eff_trace_id,
                                    span_id=att_span_id,
                                    parent_span_id=step_span_id,
                                    owner_id=principal.owner_id,
                                    task_id=eff_task_id,
                                    run_id=run_id,
                                    step_id=step.step_id,
                                    stage="execution",
                                    status="ok" if att_ok else "error",
                                    duration_ms=att_dur,
                                    error=None if att_ok else str(last_res.get("error") or "failed"),
                                    attributes={"service": step.assigned_agent_or_tool, "attempt": attempt_num},
                                    started_at=att_started,
                                    ended_at=time.time(),
                                )
                                if att_ok:
                                    break
                            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
                            step_ok = bool(last_res.get("success"))
                            self._safe_record_span(
                                name=f"orchestrator.step.{step.assigned_agent_or_tool}",
                                trace_id=eff_trace_id,
                                span_id=step_span_id,
                                parent_span_id=root_span_id,
                                owner_id=principal.owner_id,
                                task_id=eff_task_id,
                                run_id=run_id,
                                step_id=step.step_id,
                                stage="execution",
                                status="ok" if step_ok else "error",
                                duration_ms=dur_ms,
                                error=None if step_ok else str(last_res.get("error") or "failed"),
                                attributes={
                                    "service": step.assigned_agent_or_tool,
                                    "attempts": max(1, attempts_used),
                                },
                                started_at=step_started_at,
                                ended_at=time.time(),
                            )
                            self._safe_emit_event(
                                run_id=run_id,
                                owner_id=principal.owner_id,
                                stage="execution",
                                event_type="step_completed" if step_ok else "step_failed",
                                status="completed" if step_ok else "failed",
                                task_id=eff_task_id,
                                trace_id=eff_trace_id,
                                step_id=step.step_id,
                                agent_id=step.assigned_agent_or_tool,
                                payload={
                                    "service": step.assigned_agent_or_tool,
                                    "attempts": max(1, attempts_used),
                                    "duration_ms": dur_ms,
                                    "error": None if step_ok else str(last_res.get("error") or "failed"),
                                },
                            )
                            if step.assigned_agent_or_tool == "browser_use":
                                web_sources = self._extract_web_sources({"browser_use": last_res})
                                if step_ok:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="web_search_completed",
                                        status="completed",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id="browser_use",
                                        payload={
                                            "service": "browser_use",
                                            "source_count": len(web_sources),
                                            "urls": [s["url"] for s in web_sources],
                                            "injection_warnings_count": sum(
                                                1 for s in web_sources if s.get("injection_detected")
                                            ),
                                            "duration_ms": dur_ms,
                                        },
                                    )
                                else:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="web_search_failed",
                                        status="failed",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id="browser_use",
                                        payload={
                                            "service": "browser_use",
                                            "status_code": last_res.get("status_code"),
                                            "error": str(last_res.get("error") or "web_search_failed"),
                                            "message": str(last_res.get("message") or "")[:300],
                                            "duration_ms": dur_ms,
                                        },
                                    )
                            return step, last_res, dur_ms, max(1, attempts_used)

                    if len(ready_batch) > 1 and max_workers > 1:
                        with ThreadPoolExecutor(max_workers=min(len(ready_batch), max_workers)) as pool:
                            batch_out = list(pool.map(_run_one, ready_batch))
                    else:
                        batch_out = [_run_one(s) for s in ready_batch]

                    for step, res, dur_ms, attempts_used in batch_out:
                        results_by_service[step.assigned_agent_or_tool] = res
                        ctx.set_step_result(step.step_id, res)
                        if res.get("error") == "task_timeout":
                            timed_out_any = True
                        if res.get("success"):
                            completed_ids.add(step.step_id)
                            step_summaries[step.step_id] = self._step_summary(
                                step, TaskState.COMPLETED.value, verified=True, summary=self._extract_summary(res), duration_ms=dur_ms, attempts=attempts_used
                            )
                        else:
                            failed_any = True
                            step_summaries[step.step_id] = self._step_summary(
                                step, TaskState.FAILED.value, verified=False, error=str(res.get("message") or res.get("error") or "Step failed"), duration_ms=dur_ms, attempts=attempts_used
                            )

                    remaining = [s for s in remaining if s.step_id not in {b[0].step_id for b in batch_out}]
                    if failed_any or timed_out_any:
                        break

                return self._verify_and_finalize(
                    principal=principal,
                    req_id=req_id,
                    task_id=eff_task_id,
                    run_id=run_id,
                    trace_id=eff_trace_id,
                    root_span_id=root_span_id,
                    parent_span_id=parent_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    sid=sid,
                    prompt=prompt,
                    plan=plan,
                    approval_granted=approval_granted,
                    cancelled_any=cancelled_any,
                    timed_out_any=timed_out_any,
                    failed_any=failed_any,
                    step_summaries=step_summaries,
                    results_by_service=results_by_service,
                    ctx=ctx,
                )
            finally:
                with self._cancel_lock:
                    self._cancel_flags.pop(eff_task_id, None)

    # --- Async Orchestration (Used by FastAPI Gateway endpoints; blocking I/O offloaded via asyncio.to_thread) ---

    async def execute_async(
        self,
        *,
        principal: Principal,
        prompt: str,
        session_id: str | None = None,
        request_context: dict[str, Any] | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        task_id: str | None = None,
        rerun: bool = False,
        use_persistent_memory: bool = False,
        approved_task_id: str | None = None,
        approved_plan: ExecutionPlan | None = None,
        job_id: str | None = None,
        task_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        if not principal.has_scope("chat"):
            return await asyncio.to_thread(self._scope_denied_response, principal, req_id, session_id)

        eff_task_id = approved_task_id or task_id or f"task_{uuid.uuid4().hex[:12]}"
        run_id = new_run_id()
        eff_trace_id = (trace_id or "").strip() or new_trace_id()
        root_span_id = new_span_id()
        run_t0 = time.monotonic()
        run_started_at = time.time()
        approval_granted = approved_task_id is not None

        with bind_log_context(
            request_id=req_id,
            trace_id=eff_trace_id,
            task_id=eff_task_id,
            run_id=run_id,
        ):
            sid, history, ctx = await asyncio.to_thread(
                self._initialize_request_context,
                principal=principal,
                prompt=prompt,
                session_id=session_id,
                request_context=request_context,
                req_id=req_id,
                use_persistent_memory=use_persistent_memory,
                task_id=eff_task_id,
                run_id=run_id,
                trace_id=eff_trace_id,
                approval_granted=approval_granted,
                allow_rerun=rerun,
                run_started_at=run_started_at,
            )

            plan_t0 = time.monotonic()
            plan_started_at = time.time()
            plan_span_id = new_span_id()
            if approved_plan is not None:
                plan = approved_plan
                decision_lang = "en"
            else:
                decision = await asyncio.to_thread(self._intent_engine.classify, prompt, session_history=history)
                plan = self._planner.build_plan(prompt, decision, principal=principal)
                decision_lang = decision.language
            if task_timeout_seconds is not None:
                plan = plan.model_copy(update={"budget_timeout_seconds": max(0.05, float(task_timeout_seconds))})
            ctx.intent = plan.intent.value
            plan_dur_ms = round((time.monotonic() - plan_t0) * 1000.0, 2)
            self._safe_record_span(
                name="orchestrator.planning",
                trace_id=eff_trace_id,
                span_id=plan_span_id,
                parent_span_id=root_span_id,
                owner_id=principal.owner_id,
                task_id=eff_task_id,
                run_id=run_id,
                stage="planning",
                status="ok",
                duration_ms=plan_dur_ms,
                attributes={"intent": plan.intent.value, "step_count": len(plan.steps), "action": plan.action.value},
                started_at=plan_started_at,
                ended_at=time.time(),
            )
            self._safe_emit_event(
                run_id=run_id,
                owner_id=principal.owner_id,
                stage="planning",
                event_type="plan_created",
                status="planned",
                task_id=eff_task_id,
                trace_id=eff_trace_id,
                payload={"intent": plan.intent.value, "step_count": len(plan.steps), "duration_ms": plan_dur_ms},
            )

            # Fast-path: Direct conversation (Ollama chat) or clarification/fallback (ZERO agent execution!)
            if plan.bypass_planning:
                if plan.action == RoutingAction.DIRECT_REPLY:
                    ollama_res = await default_http_client.direct_ollama_chat(prompt, history=history)
                    if ollama_res.get("success") and ollama_res.get("response"):
                        reply_text = ollama_res["response"]
                    else:
                        reply_text = self._offline_direct_reply(prompt, decision_lang, ollama_res.get("message"))
                else:
                    reply_text = plan.clarification_question or "Please clarify your request; no tools were executed."
                return await asyncio.to_thread(
                    self._finalize_bypass_response,
                    principal=principal,
                    req_id=req_id,
                    task_id=eff_task_id,
                    run_id=run_id,
                    trace_id=eff_trace_id,
                    root_span_id=root_span_id,
                    parent_span_id=parent_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    sid=sid,
                    prompt=prompt,
                    plan=plan,
                    reply_text=reply_text,
                    approval_granted=approval_granted,
                    ctx=ctx,
                )

            early = await asyncio.to_thread(
                self._validate_plan_and_policies,
                principal=principal,
                req_id=req_id,
                task_id=eff_task_id,
                run_id=run_id,
                trace_id=eff_trace_id,
                root_span_id=root_span_id,
                parent_span_id=parent_span_id,
                run_t0=run_t0,
                run_started_at=run_started_at,
                sid=sid,
                prompt=prompt,
                plan=plan,
                approval_granted=approval_granted,
                ctx=ctx,
            )
            if early is not None:
                return early

            cancel_evt = threading.Event()
            with self._cancel_lock:
                self._cancel_flags[eff_task_id] = cancel_evt

            step_summaries: dict[str, dict[str, Any]] = {}
            results_by_service: dict[str, dict[str, Any]] = {}
            completed_ids: set[str] = set()
            failed_any = False
            cancelled_any = False
            timed_out_any = False
            budget_s = min(plan.budget_timeout_seconds, settings.max_task_timeout_seconds)
            deadline = time.monotonic() + budget_s
            step_sem = asyncio.Semaphore(max(1, settings.max_concurrent_steps))

            try:
                remaining = list(plan.steps)
                while remaining:
                    if cancel_evt.is_set():
                        cancelled_any = True
                        break
                    if time.monotonic() >= deadline:
                        timed_out_any = True
                        cancel_evt.set()
                        break

                    ready_batch = [s for s in remaining if all(dep in completed_ids for dep in s.dependencies)]
                    if not ready_batch:
                        failed_any = True
                        break

                    async def _dispatch_step(step: PlanStep) -> tuple[PlanStep, dict[str, Any], float, int]:
                        async with step_sem:
                            t0 = time.monotonic()
                            step_started_at = time.time()
                            step_span_id = new_span_id()
                            payload = self._build_step_payload(
                                task_id=eff_task_id,
                                step=step,
                                prompt=prompt,
                                sid=sid,
                                ctx=ctx,
                                results_by_service=results_by_service,
                                approval_granted=approval_granted,
                            )
                            self._safe_emit_event(
                                run_id=run_id,
                                owner_id=principal.owner_id,
                                stage="execution",
                                event_type="step_started",
                                status="running",
                                task_id=eff_task_id,
                                trace_id=eff_trace_id,
                                step_id=step.step_id,
                                agent_id=step.assigned_agent_or_tool,
                                payload={"service": step.assigned_agent_or_tool},
                            )
                            if step.assigned_agent_or_tool == "browser_use":
                                self._safe_emit_event(
                                    run_id=run_id,
                                    owner_id=principal.owner_id,
                                    stage="execution",
                                    event_type="web_search_started",
                                    status="running",
                                    task_id=eff_task_id,
                                    trace_id=eff_trace_id,
                                    step_id=step.step_id,
                                    agent_id="browser_use",
                                    payload={"service": "browser_use"},
                                )
                            attempts = 1 + (step.max_retries if step.idempotent else 0)
                            attempts_used = 0
                            last_res: dict[str, Any] = {"success": False, "error": "dispatch_failed"}
                            for attempt_num in range(1, attempts + 1):
                                if cancel_evt.is_set():
                                    last_res = {"success": False, "status_code": 499, "error": "cancelled", "message": "Cancelled"}
                                    break
                                rem_budget = deadline - time.monotonic()
                                if rem_budget <= 0:
                                    last_res = {"success": False, "status_code": 504, "error": "task_timeout", "message": "Task timeout budget exceeded."}
                                    break
                                attempts_used = attempt_num
                                if attempt_num > 1:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="step_retry",
                                        status="retrying",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id=step.assigned_agent_or_tool,
                                        payload={"attempt": attempt_num, "max_attempts": attempts},
                                    )
                                last_res = await self._dispatcher.dispatch(
                                    step.assigned_agent_or_tool,
                                    payload,
                                    timeout=min(step.timeout_seconds, max(0.5, rem_budget)),
                                    request_id=req_id,
                                    owner_id=principal.owner_id,
                                    task_id=eff_task_id,
                                    run_id=run_id,
                                    step_id=step.step_id,
                                    job_id=job_id,
                                    trace_id=eff_trace_id,
                                    parent_span_id=step_span_id,
                                    attempt=attempt_num,
                                )
                                if last_res.get("success"):
                                    break
                            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
                            step_ok = bool(last_res.get("success"))
                            self._safe_record_span(
                                name=f"orchestrator.step.{step.assigned_agent_or_tool}",
                                trace_id=eff_trace_id,
                                span_id=step_span_id,
                                parent_span_id=root_span_id,
                                owner_id=principal.owner_id,
                                task_id=eff_task_id,
                                run_id=run_id,
                                step_id=step.step_id,
                                stage="execution",
                                status="ok" if step_ok else "error",
                                duration_ms=dur_ms,
                                error=None if step_ok else str(last_res.get("error") or "failed"),
                                attributes={
                                    "service": step.assigned_agent_or_tool,
                                    "attempts": max(1, attempts_used),
                                },
                                started_at=step_started_at,
                                ended_at=time.time(),
                            )
                            self._safe_emit_event(
                                run_id=run_id,
                                owner_id=principal.owner_id,
                                stage="execution",
                                event_type="step_completed" if step_ok else "step_failed",
                                status="completed" if step_ok else "failed",
                                task_id=eff_task_id,
                                trace_id=eff_trace_id,
                                step_id=step.step_id,
                                agent_id=step.assigned_agent_or_tool,
                                payload={
                                    "service": step.assigned_agent_or_tool,
                                    "attempts": max(1, attempts_used),
                                    "duration_ms": dur_ms,
                                    "error": None if step_ok else str(last_res.get("error") or "failed"),
                                },
                            )
                            if step.assigned_agent_or_tool == "browser_use":
                                web_sources = self._extract_web_sources({"browser_use": last_res})
                                if step_ok:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="web_search_completed",
                                        status="completed",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id="browser_use",
                                        payload={
                                            "service": "browser_use",
                                            "source_count": len(web_sources),
                                            "urls": [s["url"] for s in web_sources],
                                            "injection_warnings_count": sum(
                                                1 for s in web_sources if s.get("injection_detected")
                                            ),
                                            "duration_ms": dur_ms,
                                        },
                                    )
                                else:
                                    self._safe_emit_event(
                                        run_id=run_id,
                                        owner_id=principal.owner_id,
                                        stage="execution",
                                        event_type="web_search_failed",
                                        status="failed",
                                        task_id=eff_task_id,
                                        trace_id=eff_trace_id,
                                        step_id=step.step_id,
                                        agent_id="browser_use",
                                        payload={
                                            "service": "browser_use",
                                            "status_code": last_res.get("status_code"),
                                            "error": str(last_res.get("error") or "web_search_failed"),
                                            "message": str(last_res.get("message") or "")[:300],
                                            "duration_ms": dur_ms,
                                        },
                                    )
                            return step, last_res, dur_ms, max(1, attempts_used)

                    batch_out = await asyncio.gather(*[_dispatch_step(s) for s in ready_batch])
                    for step, res, dur_ms, attempts_used in batch_out:
                        results_by_service[step.assigned_agent_or_tool] = res
                        ctx.set_step_result(step.step_id, res)
                        if res.get("error") == "task_timeout":
                            timed_out_any = True
                        data = res.get("data") if isinstance(res.get("data"), dict) else {}
                        for art_path in data.get("artifacts", []) if isinstance(data.get("artifacts"), list) else []:
                            if isinstance(art_path, str):
                                rec = await asyncio.to_thread(
                                    self._artifacts.register,
                                    principal.owner_id,
                                    art_path,
                                    session_id=sid,
                                    task_id=eff_task_id,
                                )
                                if rec:
                                    ctx.add_artifact(rec)
                        if res.get("success"):
                            completed_ids.add(step.step_id)
                            step_summaries[step.step_id] = self._step_summary(
                                step, TaskState.COMPLETED.value, verified=True, summary=self._extract_summary(res), duration_ms=dur_ms, attempts=attempts_used
                            )
                        else:
                            failed_any = True
                            step_summaries[step.step_id] = self._step_summary(
                                step, TaskState.FAILED.value, verified=False, error=str(res.get("message") or res.get("error") or "Step failed"), duration_ms=dur_ms, attempts=attempts_used
                            )

                    remaining = [s for s in remaining if s.step_id not in {b[0].step_id for b in batch_out}]
                    if failed_any or timed_out_any:
                        break

                return await asyncio.to_thread(
                    self._verify_and_finalize,
                    principal=principal,
                    req_id=req_id,
                    task_id=eff_task_id,
                    run_id=run_id,
                    trace_id=eff_trace_id,
                    root_span_id=root_span_id,
                    parent_span_id=parent_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    sid=sid,
                    prompt=prompt,
                    plan=plan,
                    approval_granted=approval_granted,
                    cancelled_any=cancelled_any,
                    timed_out_any=timed_out_any,
                    failed_any=failed_any,
                    step_summaries=step_summaries,
                    results_by_service=results_by_service,
                    ctx=ctx,
                )
            finally:
                with self._cancel_lock:
                    self._cancel_flags.pop(eff_task_id, None)

    def rerun_task_sync(
        self,
        *,
        principal: Principal,
        task_id: str,
        request_id: str | None = None,
        step_runner: SyncStepRunner | None = None,
        direct_responder: SyncDirectResponder | None = None,
        task_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Re-execute an existing task from the beginning under a brand-new run_id and trace_id."""
        task = self.get_task(principal.owner_id, task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        return self.execute_sync(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            request_id=request_id,
            task_id=task_id,
            rerun=True,
            step_runner=step_runner,
            direct_responder=direct_responder,
            task_timeout_seconds=task_timeout_seconds,
        )

    async def rerun_task_async(
        self,
        *,
        principal: Principal,
        task_id: str,
        request_id: str | None = None,
        task_timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Re-execute an existing task asynchronously under a brand-new run_id and trace_id."""
        task = await asyncio.to_thread(self.get_task, principal.owner_id, task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        return await self.execute_async(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            request_id=request_id,
            task_id=task_id,
            rerun=True,
            task_timeout_seconds=task_timeout_seconds,
        )

    def decide_approval_sync(
        self,
        *,
        principal: Principal,
        task_id: str,
        decision: str,
        request_id: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        step_runner: SyncStepRunner | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        task, frozen_plan = self._consume_or_reject_approval(
            principal=principal,
            task_id=task_id,
            decision=decision,
            request_id=request_id,
            now=now,
        )
        if decision == "reject":
            return task

        return self.execute_sync(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            request_id=request_id,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            step_runner=step_runner,
            approved_task_id=task_id,
            approved_plan=frozen_plan,
        )

    async def decide_approval_async(
        self,
        *,
        principal: Principal,
        task_id: str,
        decision: str,
        request_id: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        task, frozen_plan = await asyncio.to_thread(
            self._consume_or_reject_approval,
            principal=principal,
            task_id=task_id,
            decision=decision,
            request_id=request_id,
            now=now,
        )
        if decision == "reject":
            return task

        return await self.execute_async(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            request_id=request_id,
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            approved_task_id=task_id,
            approved_plan=frozen_plan,
        )

    # --- Helpers ---

    @staticmethod
    def _verify_step_result(res: dict[str, Any]) -> bool:
        if not res or not res.get("success"):
            return False
        data = res.get("data")
        if data is None:
            return False
        if isinstance(data, dict) and data.get("status") == "failed":
            return False
        return True

    @staticmethod
    def _step_summary(
        step: PlanStep,
        state: str,
        *,
        verified: bool = False,
        summary: str = "",
        error: str | None = None,
        duration_ms: float | None = None,
        attempts: int = 1,
    ) -> dict[str, Any]:
        return {
            "step_id": step.step_id,
            "objective": step.objective,
            "agent_or_tool": step.assigned_agent_or_tool,
            "dependencies": list(step.dependencies),
            "risk_level": step.risk_level.value,
            "state": state,
            "verified": verified,
            "summary": summary,
            "error": error,
            "duration_ms": duration_ms,
            "attempts": attempts,
        }

    @staticmethod
    def _extract_web_sources(results: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        """Collect bounded untrusted source provenance records from web-research step outputs."""
        collected: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for res in results.values():
            if not isinstance(res, dict):
                continue
            data = res.get("data")
            if not isinstance(data, dict):
                continue
            inner = data.get("result")
            if not isinstance(inner, dict):
                continue
            raw_sources = inner.get("sources")
            if not isinstance(raw_sources, list):
                continue
            for item in raw_sources:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                if not (url.startswith("http://") or url.startswith("https://")) or url in seen_urls:
                    continue
                seen_urls.add(url)
                collected.append(
                    {
                        "title": str(item.get("title") or url)[:200],
                        "url": url,
                        "collected_at": item.get("collected_at"),
                        "collected_at_iso": item.get("collected_at_iso"),
                        "snippet": str(item.get("snippet") or "")[:1200],
                        "source_tool": str(item.get("source_tool") or "browser_use.web_research"),
                        "service": str(item.get("service") or "browser_use"),
                        "trusted": False,
                        "injection_detected": bool(item.get("injection_detected")),
                        "injection_signals": list(item.get("injection_signals") or []),
                    }
                )
        return collected

    @staticmethod
    def _extract_summary(res: dict[str, Any]) -> str:
        data = res.get("data")
        if isinstance(data, dict):
            inner = data.get("result", data)
            if isinstance(inner, dict):
                if inner.get("mode") == "web_research" and inner.get("summary"):
                    return str(inner["summary"])[:4000]
                for key in ("final_output", "final_report", "summary", "content"):
                    if key in inner and inner[key]:
                        return str(inner[key])[:400]
            return str(inner)[:400]
        return str(data or "Completed")[:400]

    @classmethod
    def _synthesize_success_text(cls, plan: ExecutionPlan, results: dict[str, dict[str, Any]]) -> str:
        # Preserve full grounded web-research summary & exact cited URLs without truncation/fabrication
        if len(plan.steps) == 1 and plan.steps[0].assigned_agent_or_tool == "browser_use":
            res = results.get("browser_use", {})
            data = res.get("data") if isinstance(res, dict) else None
            inner = data.get("result") if isinstance(data, dict) else None
            if isinstance(inner, dict) and inner.get("mode") == "web_research" and inner.get("summary"):
                return str(inner["summary"])
        lines = [f"Completed {plan.intent.value} ({len(plan.steps)} verified step(s))."]
        for step in plan.steps:
            res = results.get(step.assigned_agent_or_tool, {})
            lines.append(f"- [{step.assigned_agent_or_tool}] {cls._extract_summary(res)}")
        return "\n".join(lines)

    @staticmethod
    def _synthesize_failure_text(results: dict[str, dict[str, Any]]) -> str:
        errs = [
            f"{svc}: {res.get('message') or res.get('error') or 'failed'}"
            for svc, res in results.items()
            if not res.get("success")
        ]
        return "Execution failed — " + "; ".join(errs) if errs else "Execution failed."

    @staticmethod
    def _offline_direct_reply(prompt: str, lang: str, ollama_error: str | None = None) -> str:
        note = f" ({ollama_error})" if ollama_error else ""
        if lang == "ar":
            return f"تمت معالجة رسالتك بأمان في وضع المحادثة المباشرة دون تشغيل أي أدوات تنفيذية. خدمة Ollama المحلية غير متصلة حالياً{note}."
        return f"Handled safely in direct conversation mode without invoking execution agents. Local Ollama is currently unavailable{note}."

    @staticmethod
    def _build_response(
        request_id: str,
        task_id: str,
        session_id: str,
        state: TaskState,
        prompt: str,
        plan: ExecutionPlan,
        steps: list[dict[str, Any]],
        results: dict[str, dict[str, Any]],
        response_text: str,
        ctx: RequestContext,
        *,
        run_id: str | None = None,
        trace_id: str | None = None,
        approval_id: str | None = None,
        approval_expires_at: float | None = None,
    ) -> dict[str, Any]:
        sources = Orchestrator._extract_web_sources(results)
        flags = list(plan.security_flags)
        if any(s.get("injection_detected") for s in sources) and "untrusted_web_injection_detected" not in flags:
            flags.append("untrusted_web_injection_detected")
        return {
            "request_id": request_id,
            "task_id": task_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "session_id": session_id,
            "state": state.value,
            "prompt": prompt,
            "intent": plan.intent.value,
            "action": plan.action.value,
            "confidence": plan.confidence,
            "risk_level": plan.risk_level.value,
            "requires_approval": plan.requires_approval,
            "approval_id": approval_id,
            "approval_expires_at": approval_expires_at,
            "plan": [s.assigned_agent_or_tool for s in plan.steps],
            "steps": steps,
            "results": results,
            "response": response_text,
            "clarification_question": plan.clarification_question,
            "security_flags": flags,
            "sources": sources,
            "context": ctx.export_summary(),
            "artifacts": ctx.artifacts,
        }


orchestrator = Orchestrator()
