"""Controlled Orchestrator State Machine with SQLite task persistence, DAG execution, approvals, and verification."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from typing import Any, Awaitable, Callable

from app.artifacts.manager import ArtifactManager, artifacts as default_artifacts
from app.config import settings
from app.memory.session import MemoryManager, OwnershipError, memory_manager as default_memory
from app.orchestration.task_planner import ExecutionPlan, PlanStep, TaskPlanner, task_planner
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
        artifact_mgr: ArtifactManager | None = None,
        engine: IntentEngine | None = None,
        planner: TaskPlanner | None = None,
        registry: ToolRegistry | None = None,
        policy: PolicyEngine | None = None,
        disp: Dispatcher | None = None,
    ) -> None:
        self._db = database or default_db
        self._memory = memory or default_memory
        self._artifacts = artifact_mgr or default_artifacts
        self._intent_engine = engine or intent_engine
        self._planner = planner or task_planner
        self._tool_registry = registry or tool_registry
        self._policy = policy or policy_engine
        self._dispatcher = disp or default_dispatcher
        self._cancel_flags: dict[str, threading.Event] = {}
        self._cancel_lock = threading.Lock()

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
    ) -> None:
        now = time.time()
        with self._db.connection() as conn:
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
                if prev_state != state and state not in VALID_TRANSITIONS.get(prev_state, set()):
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
        self._db.record_audit("task_cancel", "cancelled", owner_id=owner_id, resource=task_id)
        return self.get_task(owner_id, task_id) or task

    # --- Synchronous Orchestration (Deterministic for Tests & Sync Workers) ---

    def execute_sync(
        self,
        *,
        principal: Principal,
        prompt: str,
        session_id: str | None = None,
        request_context: dict[str, Any] | None = None,
        request_id: str | None = None,
        use_persistent_memory: bool = False,
        step_runner: SyncStepRunner | None = None,
        direct_responder: SyncDirectResponder | None = None,
        approved_task_id: str | None = None,
    ) -> dict[str, Any]:
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        if not principal.has_scope("chat"):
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
        sid = self._memory.ensure_session(principal.owner_id, session_id, title=prompt[:60])
        history = self._memory.get_history(principal.owner_id, sid)
        user_mem = self._memory.get_user_memory(principal.owner_id) if use_persistent_memory else []

        ctx = RequestContext(
            request_id=req_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            request_data=request_context or {},
            session_history=history,
            user_memory=user_mem,
        )

        task_id = approved_task_id or f"task_{uuid.uuid4().hex[:12]}"
        approval_granted = approved_task_id is not None

        if not approval_granted:
            self._memory.add_message(principal.owner_id, sid, "user", {"prompt": prompt, "request_id": req_id})
            self._save_task(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                intent="pending",
                state=TaskState.PENDING,
                risk_level="low",
                requires_approval=False,
                approval_status=None,
                plan={},
                results={},
            )
            self._save_task(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                intent="planning",
                state=TaskState.PLANNING,
                risk_level="low",
                requires_approval=False,
                approval_status=None,
                plan={},
                results={},
            )

        decision = self._intent_engine.classify(prompt)
        plan = self._planner.build_plan(prompt, decision)
        ctx.intent = plan.intent.value

        # Fast-path 1: Direct conversation / clarification / safe fallback (NO tools/agents!)
        if plan.bypass_planning:
            if plan.action == RoutingAction.DIRECT_REPLY:
                reply_text = (
                    direct_responder(prompt, history)
                    if direct_responder
                    else self._offline_direct_reply(prompt, decision.language)
                )
            else:
                reply_text = plan.clarification_question or "Please clarify your request; no tools were executed."

            final_state = TaskState.WAITING_FOR_APPROVAL if plan.requires_approval else TaskState.COMPLETED
            self._save_task(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                intent=plan.intent.value,
                state=final_state,
                risk_level=plan.risk_level.value,
                requires_approval=plan.requires_approval,
                approval_status="pending" if plan.requires_approval else None,
                plan=plan.model_dump(mode="json"),
                results={},
            )
            response_obj = self._build_response(
                req_id, task_id, sid, final_state, prompt, plan, [], {}, reply_text, ctx
            )
            self._memory.add_message(principal.owner_id, sid, "assistant", {"task_id": task_id, "response": reply_text, "intent": plan.intent.value})
            return response_obj

        # Layer: Independent Policy Validation on every planned step BEFORE execution
        for step in plan.steps:
            svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
            args = {"prompt": prompt, "workspace": svc_cfg["workspace"] if svc_cfg else None}
            self._tool_registry.validate_arguments(step.assigned_agent_or_tool, args)
            pol = self._policy.evaluate_tool_call(
                principal=principal,
                tool_name=step.assigned_agent_or_tool,
                required_scope="chat",
                risk_level=step.risk_level,
                arguments=args,
                approval_granted=approval_granted,
                request_id=req_id,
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
                    msg = f"Approval required before executing '{step.assigned_agent_or_tool}': {pol.reason}"
                    return self._build_response(
                        req_id, task_id, sid, TaskState.WAITING_FOR_APPROVAL, prompt, plan,
                        [self._step_summary(s, TaskState.WAITING_FOR_APPROVAL.value) for s in plan.steps],
                        {}, msg, ctx,
                    )
                # Hard policy denial (SSRF, workspace escape, sandbox required, forbidden scope)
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
                return self._build_response(
                    req_id, task_id, sid, TaskState.FAILED, prompt, plan,
                    [self._step_summary(s, TaskState.FAILED.value, error=pol.reason) for s in plan.steps],
                    {}, f"Blocked by security policy: {pol.reason}", ctx,
                )

        # Transition READY -> RUNNING
        self._save_task(
            task_id=task_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            intent=plan.intent.value,
            state=TaskState.READY,
            risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval,
            approval_status="approved" if approval_granted else None,
            plan=plan.model_dump(mode="json"),
            results={},
        )
        self._save_task(
            task_id=task_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            intent=plan.intent.value,
            state=TaskState.RUNNING,
            risk_level=plan.risk_level.value,
            requires_approval=plan.requires_approval,
            approval_status="approved" if approval_granted else None,
            plan=plan.model_dump(mode="json"),
            results={},
        )

        cancel_evt = threading.Event()
        with self._cancel_lock:
            self._cancel_flags[task_id] = cancel_evt

        step_summaries: dict[str, dict[str, Any]] = {}
        results_by_service: dict[str, dict[str, Any]] = {}
        completed_ids: set[str] = set()
        failed_any = False
        cancelled_any = False

        try:
            remaining = list(plan.steps)
            while remaining:
                if cancel_evt.is_set():
                    cancelled_any = True
                    break

                ready_batch = [s for s in remaining if all(dep in completed_ids for dep in s.dependencies)]
                if not ready_batch:
                    failed_any = True
                    break

                def _run_one(step: PlanStep) -> tuple[PlanStep, dict[str, Any], float]:
                    t0 = time.monotonic()
                    svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
                    payload = {
                        "task_id": f"{task_id}:{step.step_id}",
                        "prompt": prompt,
                        "session_id": sid,
                        "context": ctx.to_agent_payload_context(),
                        "artifacts": ctx.artifacts,
                        "workspace": svc_cfg["workspace"] if svc_cfg else None,
                        "previous_results": {k: results_by_service[k] for k in results_by_service},
                        "approved": approval_granted,
                    }
                    attempts = 1 + (step.max_retries if step.idempotent else 0)
                    last_res: dict[str, Any] = {"success": False, "error": "no_runner", "message": "No step runner configured."}
                    for _attempt in range(attempts):
                        if cancel_evt.is_set():
                            last_res = {"success": False, "status_code": 499, "error": "cancelled", "message": "Cancelled"}
                            break
                        if step_runner is not None:
                            last_res = step_runner(step, payload)
                        if last_res.get("success"):
                            break
                    return step, last_res, round((time.monotonic() - t0) * 1000.0, 2)

                if len(ready_batch) > 1:
                    with ThreadPoolExecutor(max_workers=min(len(ready_batch), 4)) as pool:
                        batch_out = list(pool.map(_run_one, ready_batch))
                else:
                    batch_out = [_run_one(ready_batch[0])]

                for step, res, dur_ms in batch_out:
                    results_by_service[step.assigned_agent_or_tool] = res
                    ctx.set_step_result(step.step_id, res)
                    if res.get("success"):
                        completed_ids.add(step.step_id)
                        step_summaries[step.step_id] = self._step_summary(
                            step, TaskState.COMPLETED.value, verified=True, summary=self._extract_summary(res), duration_ms=dur_ms
                        )
                    else:
                        failed_any = True
                        step_summaries[step.step_id] = self._step_summary(
                            step, TaskState.FAILED.value, verified=False, error=str(res.get("message") or res.get("error") or "Step failed"), duration_ms=dur_ms
                        )

                remaining = [s for s in remaining if s.step_id not in {b[0].step_id for b in batch_out}]
                if failed_any:
                    break

            # VERIFYING stage
            if cancelled_any:
                final_state = TaskState.CANCELLED
                final_text = "Task was cancelled."
            elif failed_any:
                final_state = TaskState.FAILED
                final_text = self._synthesize_failure_text(results_by_service)
            else:
                self._save_task(
                    task_id=task_id,
                    owner_id=principal.owner_id,
                    session_id=sid,
                    prompt=prompt,
                    intent=plan.intent.value,
                    state=TaskState.VERIFYING,
                    risk_level=plan.risk_level.value,
                    requires_approval=plan.requires_approval,
                    approval_status="approved" if approval_granted else None,
                    plan=plan.model_dump(mode="json"),
                    results=results_by_service,
                )
                all_verified = all(
                    self._verify_step_result(results_by_service.get(s.assigned_agent_or_tool, {}))
                    for s in plan.steps
                )
                if all_verified:
                    final_state = TaskState.COMPLETED
                    final_text = self._synthesize_success_text(plan, results_by_service)
                else:
                    final_state = TaskState.FAILED
                    final_text = "Result verification failed: downstream agent produced empty or invalid output."

            self._save_task(
                task_id=task_id,
                owner_id=principal.owner_id,
                session_id=sid,
                prompt=prompt,
                intent=plan.intent.value,
                state=final_state,
                risk_level=plan.risk_level.value,
                requires_approval=plan.requires_approval,
                approval_status="approved" if approval_granted else None,
                plan=plan.model_dump(mode="json"),
                results=results_by_service,
                error=None if final_state == TaskState.COMPLETED else final_text,
            )
            ordered_summaries = [
                step_summaries.get(s.step_id, self._step_summary(s, TaskState.CANCELLED.value if cancelled_any else TaskState.PENDING.value))
                for s in plan.steps
            ]
            self._memory.add_message(
                principal.owner_id,
                sid,
                "assistant",
                {"task_id": task_id, "state": final_state.value, "response": final_text, "intent": plan.intent.value},
            )
            return self._build_response(
                req_id, task_id, sid, final_state, prompt, plan, ordered_summaries, results_by_service, final_text, ctx
            )
        finally:
            with self._cancel_lock:
                self._cancel_flags.pop(task_id, None)

    # --- Async Orchestration (Used by FastAPI Gateway endpoints) ---

    async def execute_async(
        self,
        *,
        principal: Principal,
        prompt: str,
        session_id: str | None = None,
        request_context: dict[str, Any] | None = None,
        request_id: str | None = None,
        use_persistent_memory: bool = False,
        approved_task_id: str | None = None,
    ) -> dict[str, Any]:
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        if not principal.has_scope("chat"):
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
        sid = self._memory.ensure_session(principal.owner_id, session_id, title=prompt[:60])
        history = self._memory.get_history(principal.owner_id, sid)
        user_mem = self._memory.get_user_memory(principal.owner_id) if use_persistent_memory else []

        ctx = RequestContext(
            request_id=req_id,
            owner_id=principal.owner_id,
            session_id=sid,
            prompt=prompt,
            request_data=request_context or {},
            session_history=history,
            user_memory=user_mem,
        )

        task_id = approved_task_id or f"task_{uuid.uuid4().hex[:12]}"
        approval_granted = approved_task_id is not None

        if not approval_granted:
            self._memory.add_message(principal.owner_id, sid, "user", {"prompt": prompt, "request_id": req_id})
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent="pending", state=TaskState.PENDING, risk_level="low",
                requires_approval=False, approval_status=None, plan={}, results={},
            )
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent="planning", state=TaskState.PLANNING, risk_level="low",
                requires_approval=False, approval_status=None, plan={}, results={},
            )

        decision = self._intent_engine.classify(prompt)
        plan = self._planner.build_plan(prompt, decision)
        ctx.intent = plan.intent.value

        # Fast-path: Direct conversation (Ollama chat) or clarification/fallback (ZERO agent execution!)
        if plan.bypass_planning:
            if plan.action == RoutingAction.DIRECT_REPLY:
                ollama_res = await default_http_client.direct_ollama_chat(prompt, history=history)
                if ollama_res.get("success") and ollama_res.get("response"):
                    reply_text = ollama_res["response"]
                else:
                    reply_text = self._offline_direct_reply(prompt, decision.language, ollama_res.get("message"))
            else:
                reply_text = plan.clarification_question or "Please clarify your request; no tools were executed."

            final_state = TaskState.WAITING_FOR_APPROVAL if plan.requires_approval else TaskState.COMPLETED
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent=plan.intent.value, state=final_state, risk_level=plan.risk_level.value,
                requires_approval=plan.requires_approval,
                approval_status="pending" if plan.requires_approval else None,
                plan=plan.model_dump(mode="json"), results={},
            )
            self._memory.add_message(principal.owner_id, sid, "assistant", {"task_id": task_id, "response": reply_text, "intent": plan.intent.value})
            return self._build_response(req_id, task_id, sid, final_state, prompt, plan, [], {}, reply_text, ctx)

        # Policy validation on every step
        for step in plan.steps:
            svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
            args = {"prompt": prompt, "workspace": svc_cfg["workspace"] if svc_cfg else None}
            self._tool_registry.validate_arguments(step.assigned_agent_or_tool, args)
            pol = self._policy.evaluate_tool_call(
                principal=principal,
                tool_name=step.assigned_agent_or_tool,
                required_scope="chat",
                risk_level=step.risk_level,
                arguments=args,
                approval_granted=approval_granted,
                request_id=req_id,
            )
            if not pol.allowed:
                if pol.requires_approval:
                    self._save_task(
                        task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                        intent=plan.intent.value, state=TaskState.WAITING_FOR_APPROVAL,
                        risk_level=plan.risk_level.value, requires_approval=True,
                        approval_status="pending", plan=plan.model_dump(mode="json"), results={},
                    )
                    msg = f"Approval required before executing '{step.assigned_agent_or_tool}': {pol.reason}"
                    return self._build_response(
                        req_id, task_id, sid, TaskState.WAITING_FOR_APPROVAL, prompt, plan,
                        [self._step_summary(s, TaskState.WAITING_FOR_APPROVAL.value) for s in plan.steps],
                        {}, msg, ctx,
                    )
                self._save_task(
                    task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                    intent=plan.intent.value, state=TaskState.FAILED,
                    risk_level=plan.risk_level.value, requires_approval=False,
                    approval_status="denied_by_policy", plan=plan.model_dump(mode="json"),
                    results={}, error=pol.reason,
                )
                return self._build_response(
                    req_id, task_id, sid, TaskState.FAILED, prompt, plan,
                    [self._step_summary(s, TaskState.FAILED.value, error=pol.reason) for s in plan.steps],
                    {}, f"Blocked by security policy: {pol.reason}", ctx,
                )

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

        cancel_evt = threading.Event()
        with self._cancel_lock:
            self._cancel_flags[task_id] = cancel_evt

        step_summaries: dict[str, dict[str, Any]] = {}
        results_by_service: dict[str, dict[str, Any]] = {}
        completed_ids: set[str] = set()
        failed_any = False
        cancelled_any = False

        try:
            remaining = list(plan.steps)
            while remaining:
                if cancel_evt.is_set():
                    cancelled_any = True
                    break
                ready_batch = [s for s in remaining if all(dep in completed_ids for dep in s.dependencies)]
                if not ready_batch:
                    failed_any = True
                    break

                async def _dispatch_step(step: PlanStep) -> tuple[PlanStep, dict[str, Any], float]:
                    t0 = time.monotonic()
                    svc_cfg = self._dispatcher.get_service(step.assigned_agent_or_tool)
                    payload = {
                        "task_id": f"{task_id}:{step.step_id}",
                        "prompt": prompt,
                        "session_id": sid,
                        "context": ctx.to_agent_payload_context(),
                        "artifacts": ctx.artifacts,
                        "workspace": svc_cfg["workspace"] if svc_cfg else None,
                        "previous_results": {k: results_by_service[k] for k in results_by_service},
                        "approved": approval_granted,
                    }
                    attempts = 1 + (step.max_retries if step.idempotent else 0)
                    last_res: dict[str, Any] = {"success": False, "error": "dispatch_failed"}
                    for _ in range(attempts):
                        if cancel_evt.is_set():
                            last_res = {"success": False, "status_code": 499, "error": "cancelled", "message": "Cancelled"}
                            break
                        last_res = await self._dispatcher.dispatch(
                            step.assigned_agent_or_tool,
                            payload,
                            timeout=step.timeout_seconds,
                            request_id=req_id,
                        )
                        if last_res.get("success"):
                            break
                    return step, last_res, round((time.monotonic() - t0) * 1000.0, 2)

                batch_out = await asyncio.gather(*[_dispatch_step(s) for s in ready_batch])
                for step, res, dur_ms in batch_out:
                    results_by_service[step.assigned_agent_or_tool] = res
                    ctx.set_step_result(step.step_id, res)
                    # Register any real file artifacts produced by the agent
                    data = res.get("data") if isinstance(res.get("data"), dict) else {}
                    for art_path in data.get("artifacts", []) if isinstance(data.get("artifacts"), list) else []:
                        if isinstance(art_path, str):
                            rec = self._artifacts.register(principal.owner_id, art_path, session_id=sid, task_id=task_id)
                            if rec:
                                ctx.add_artifact(rec)
                    if res.get("success"):
                        completed_ids.add(step.step_id)
                        step_summaries[step.step_id] = self._step_summary(
                            step, TaskState.COMPLETED.value, verified=True, summary=self._extract_summary(res), duration_ms=dur_ms
                        )
                    else:
                        failed_any = True
                        step_summaries[step.step_id] = self._step_summary(
                            step, TaskState.FAILED.value, verified=False, error=str(res.get("message") or res.get("error") or "Step failed"), duration_ms=dur_ms
                        )

                remaining = [s for s in remaining if s.step_id not in {b[0].step_id for b in batch_out}]
                if failed_any:
                    break

            if cancelled_any:
                final_state = TaskState.CANCELLED
                final_text = "Task was cancelled."
            elif failed_any:
                final_state = TaskState.FAILED
                final_text = self._synthesize_failure_text(results_by_service)
            else:
                self._save_task(
                    task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                    intent=plan.intent.value, state=TaskState.VERIFYING, risk_level=plan.risk_level.value,
                    requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
                    plan=plan.model_dump(mode="json"), results=results_by_service,
                )
                all_verified = all(
                    self._verify_step_result(results_by_service.get(s.assigned_agent_or_tool, {}))
                    for s in plan.steps
                )
                final_state = TaskState.COMPLETED if all_verified else TaskState.FAILED
                final_text = (
                    self._synthesize_success_text(plan, results_by_service)
                    if all_verified
                    else "Result verification failed: downstream agent produced empty or invalid output."
                )

            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=sid, prompt=prompt,
                intent=plan.intent.value, state=final_state, risk_level=plan.risk_level.value,
                requires_approval=plan.requires_approval, approval_status="approved" if approval_granted else None,
                plan=plan.model_dump(mode="json"), results=results_by_service,
                error=None if final_state == TaskState.COMPLETED else final_text,
            )
            ordered_summaries = [
                step_summaries.get(s.step_id, self._step_summary(s, TaskState.CANCELLED.value if cancelled_any else TaskState.PENDING.value))
                for s in plan.steps
            ]
            self._memory.add_message(
                principal.owner_id,
                sid,
                "assistant",
                {"task_id": task_id, "state": final_state.value, "response": final_text, "intent": plan.intent.value},
            )
            return self._build_response(
                req_id, task_id, sid, final_state, prompt, plan, ordered_summaries, results_by_service, final_text, ctx
            )
        finally:
            with self._cancel_lock:
                self._cancel_flags.pop(task_id, None)

    def decide_approval_sync(
        self,
        *,
        principal: Principal,
        task_id: str,
        decision: str,
        step_runner: SyncStepRunner | None = None,
    ) -> dict[str, Any]:
        task = self.get_task(principal.owner_id, task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if task["state"] != TaskState.WAITING_FOR_APPROVAL.value:
            raise ValueError(f"Task '{task_id}' is not waiting for approval (state={task['state']}).")

        if decision == "reject":
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=task["session_id"],
                prompt=task["prompt"], intent=task["intent"], state=TaskState.CANCELLED,
                risk_level=task["risk_level"], requires_approval=True, approval_status="rejected",
                plan=task["plan"], results=task["results"], error="Rejected by user.",
            )
            self._db.record_audit("task_approval", "rejected", owner_id=principal.owner_id, resource=task_id)
            return self.get_task(principal.owner_id, task_id) or task

        self._db.record_audit("task_approval", "approved", owner_id=principal.owner_id, resource=task_id)
        return self.execute_sync(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            step_runner=step_runner,
            approved_task_id=task_id,
        )

    async def decide_approval_async(
        self,
        *,
        principal: Principal,
        task_id: str,
        decision: str,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        task = self.get_task(principal.owner_id, task_id)
        if task is None:
            raise KeyError(f"Task '{task_id}' not found.")
        if task["state"] != TaskState.WAITING_FOR_APPROVAL.value:
            raise ValueError(f"Task '{task_id}' is not waiting for approval (state={task['state']}).")

        if decision == "reject":
            self._save_task(
                task_id=task_id, owner_id=principal.owner_id, session_id=task["session_id"],
                prompt=task["prompt"], intent=task["intent"], state=TaskState.CANCELLED,
                risk_level=task["risk_level"], requires_approval=True, approval_status="rejected",
                plan=task["plan"], results=task["results"], error="Rejected by user.",
            )
            self._db.record_audit("task_approval", "rejected", owner_id=principal.owner_id, request_id=request_id, resource=task_id)
            return self.get_task(principal.owner_id, task_id) or task

        self._db.record_audit("task_approval", "approved", owner_id=principal.owner_id, request_id=request_id, resource=task_id)
        return await self.execute_async(
            principal=principal,
            prompt=task["prompt"],
            session_id=task["session_id"],
            request_id=request_id,
            approved_task_id=task_id,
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
        }

    @staticmethod
    def _extract_summary(res: dict[str, Any]) -> str:
        data = res.get("data")
        if isinstance(data, dict):
            inner = data.get("result", data)
            if isinstance(inner, dict):
                for key in ("final_output", "final_report", "summary", "content"):
                    if key in inner and inner[key]:
                        return str(inner[key])[:400]
            return str(inner)[:400]
        return str(data or "Completed")[:400]

    @classmethod
    def _synthesize_success_text(cls, plan: ExecutionPlan, results: dict[str, dict[str, Any]]) -> str:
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
    ) -> dict[str, Any]:
        return {
            "request_id": request_id,
            "task_id": task_id,
            "session_id": session_id,
            "state": state.value,
            "prompt": prompt,
            "intent": plan.intent.value,
            "action": plan.action.value,
            "confidence": plan.confidence,
            "risk_level": plan.risk_level.value,
            "requires_approval": plan.requires_approval,
            "plan": [s.assigned_agent_or_tool for s in plan.steps],
            "steps": steps,
            "results": results,
            "response": response_text,
            "clarification_question": plan.clarification_question,
            "security_flags": list(plan.security_flags),
            "context": ctx.export_summary(),
            "artifacts": ctx.artifacts,
        }


orchestrator = Orchestrator()
