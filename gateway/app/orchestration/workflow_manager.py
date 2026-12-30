"""Phase 4 Approval-Gated App & Workflow Manager built on existing TaskPlanner, PolicyEngine, LocalToolExecutor, and EventBus.

Key Invariants:
- Reuses existing TaskPlanner DAG validation, SQLite tasks/task_runs/approvals/execution_spans/artifacts,
  LocalToolExecutor, and ExecutionEventBus (no parallel task engine, no self-deployment, no self-privilege escalation).
- Granular per-step permissions (browser.search, browser.read, browser.fill_form, files.create,
  code.run_allowlisted_tests, email.read, email.draft, email.send, etc.) enforced fail-closed.
- Read/draft operations run automatically when permitted; sensitive external/final actions
  (email.send, form submit, file upload, publish, purchase, delete) ALWAYS pause in WAITING_FOR_APPROVAL
  with an expiring SHA-256 action-bound approval tied to exact content, recipient/URL, and step.
- Secrets stay in SecretStore by opaque reference and are NEVER persisted to prompts, SQLite, events, or logs.
- Email and web page contents are strictly untrusted data and can never trigger tools or alter permissions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from app.core.logger import logger

from app.artifacts.manager import ArtifactManager, artifacts as default_artifacts
from app.config import settings
from app.connectors.email_connector import (
    ConnectorUnavailableError,
    EmailConnector,
    UnconfiguredEmailConnector,
)
from app.connectors.form_connector import (
    FormChallengeError,
    FormSubmissionConnector,
    UnconfiguredFormConnector,
)
from app.connectors.secret_store import EnvSecretStore, SecretStore
from app.core.logger import bind_log_context, logger
from app.memory.sanitizer import sanitize_memory_text
from app.memory.session import OwnershipError
from app.observability.event_bus import ExecutionEventBus, execution_event_bus as default_event_bus
from app.observability.metrics import metrics, new_run_id, new_span_id, new_trace_id
from app.orchestration.task_planner import PlanStep, PlanValidationError, TaskPlanner, task_planner
from app.orchestration.tool_executor import LocalToolExecutor
from app.routing.intent_engine import RiskLevel
from app.security.auth import Principal
from app.security.policy import PolicyEngine, policy_engine
from app.security.url_validator import URLSecurityError, validate_url
from app.storage.database import Database, db as default_db

# Explicit step-type -> (required_permission, default_agent, risk_level, requires_explicit_approval)
STEP_CONTRACTS: dict[str, tuple[str, str, RiskLevel, bool]] = {
    "web_search": ("browser.search", "browser_use", RiskLevel.LOW, False),
    "web_read": ("browser.read", "browser_use", RiskLevel.LOW, False),
    "organize": ("chat", "workflow_organizer", RiskLevel.LOW, False),
    "file_create": ("files.create", "local_workspace", RiskLevel.MEDIUM, False),
    "run_tests": ("code.run_allowlisted_tests", "local_workspace", RiskLevel.MEDIUM, False),
    "email_read": ("email.read", "email_connector", RiskLevel.LOW, False),
    "email_draft": ("email.draft", "email_connector", RiskLevel.LOW, False),
    "email_send": ("email.send", "email_connector", RiskLevel.HIGH, True),
    "form_fill": ("browser.fill_form", "form_connector", RiskLevel.HIGH, True),
    "file_upload": ("files.upload", "external_app", RiskLevel.HIGH, True),
    "publish": ("app.publish", "external_app", RiskLevel.HIGH, True),
    "purchase": ("app.purchase", "external_app", RiskLevel.CRITICAL, True),
    "delete": ("app.delete", "external_app", RiskLevel.CRITICAL, True),
}

ALLOWED_WORKFLOW_AGENTS = frozenset(
    {"browser_use", "workflow_organizer", "local_workspace", "email_connector", "form_connector", "external_app"}
)

_SENSITIVE_PARAM_KEYS = frozenset(
    {"password", "passwd", "secret", "api_key", "apikey", "token", "authorization", "private_key", "credit_card", "cvv"}
)

WebResearchCallable = Callable[[str, list[str] | None], dict[str, Any]]


class WorkflowStepSpec(BaseModel):
    """Single validated node in a multi-step DAG workflow."""

    step_id: str = Field(..., min_length=1, max_length=64)
    objective: str = Field(..., min_length=1, max_length=500)
    step_type: str = Field(..., min_length=2, max_length=64)
    agent: str | None = Field(default=None, max_length=64)
    dependencies: list[str] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=60.0, gt=0.1, le=300.0)


class WorkflowPlanRequest(BaseModel):
    """Validated request to preview or execute a multi-step app workflow."""

    objective: str = Field(..., min_length=2, max_length=2000)
    session_id: str | None = Field(default=None, max_length=128)
    steps: list[WorkflowStepSpec] = Field(..., min_length=1, max_length=12)
    user_provided_data: dict[str, str] = Field(default_factory=dict)


class WorkflowApprovalDecision(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=500)


def _scrub_for_observability(obj: Any) -> Any:
    """Recursively strip credentials/passwords/API keys before writing to SQLite, EventBus, or logs."""
    if isinstance(obj, dict):
        clean: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _SENSITIVE_PARAM_KEYS or any(bad in kl for bad in ("password", "secret", "api_key", "token")):
                clean[k] = "[REDACTED]"
            else:
                clean[k] = _scrub_for_observability(v)
        return clean
    if isinstance(obj, list):
        return [_scrub_for_observability(x) for x in obj]
    if isinstance(obj, str):
        cleaned, _ = sanitize_memory_text(obj)
        return cleaned
    return obj


class WorkflowAppManager:
    """Manages approval-gated multi-step workflows across search, files, tests, email, and forms."""

    def __init__(
        self,
        *,
        database: Database | None = None,
        planner: TaskPlanner | None = None,
        policy: PolicyEngine | None = None,
        tool_executor: LocalToolExecutor | None = None,
        artifact_mgr: ArtifactManager | None = None,
        event_bus: ExecutionEventBus | None = None,
        secret_store: SecretStore | None = None,
        email_connector: EmailConnector | None = None,
        form_connector: FormSubmissionConnector | None = None,
        web_researcher: WebResearchCallable | None = None,
        approval_ttl_seconds: float = 600.0,
        max_parallel_steps: int | None = None,
    ) -> None:
        self._db = database or default_db
        self._planner = planner or task_planner
        self._policy = policy or policy_engine
        self._artifacts = artifact_mgr or (
            default_artifacts if (database is None or database is default_db) else ArtifactManager(database=self._db)
        )
        if event_bus is not None:
            self._event_bus = event_bus
        elif database is None or database is default_db:
            self._event_bus = default_event_bus
        else:
            self._event_bus = ExecutionEventBus(database=self._db)
        self._tool_executor = tool_executor or LocalToolExecutor(
            database=self._db,
            artifact_mgr=self._artifacts,
            event_bus=self._event_bus,
        )
        self._secret_store = secret_store or EnvSecretStore()
        self._email = email_connector or UnconfiguredEmailConnector()
        self._form = form_connector or UnconfiguredFormConnector()
        self._web_researcher = web_researcher
        self.approval_ttl_seconds = max(1.0, float(approval_ttl_seconds))
        default_par = max(2, int(settings.max_concurrent_steps))
        self.max_parallel_steps = max(1, min(int(max_parallel_steps if max_parallel_steps is not None else default_par), 8))

    def integration_status(self) -> dict[str, Any]:
        """Honest capability matrix declaring which connectors are live vs abstract/unconfigured."""
        return {
            "workspace_files_and_tests": {"configured": True, "provider": "LocalToolExecutor"},
            "web_search_and_read": {"configured": self._web_researcher is not None, "provider": "browser_use"},
            "email": {"configured": self._email.is_configured(), "provider": self._email.provider_name},
            "form_submission": {"configured": self._form.is_configured(), "provider": self._form.provider_name},
            "secret_store": {"configured": True, "provider": type(self._secret_store).__name__},
        }

    # --- DAG Validation & Action-Bound Hash Helpers ---

    def _validate_workflow_steps(
        self,
        steps: list[WorkflowStepSpec],
        *,
        principal: Principal,
        check_permissions: bool = True,
    ) -> tuple[list[dict[str, Any]], list[list[str]], list[str]]:
        """Validate DAG topology via TaskPlanner + allowlisted step types/agents + granular permissions."""
        plan_steps: list[PlanStep] = []
        enriched: list[dict[str, Any]] = []
        missing_perms: list[str] = []

        for s in steps:
            if s.step_type not in STEP_CONTRACTS:
                raise PlanValidationError(f"Unsupported or disallowed workflow step_type: '{s.step_type}'.")
            req_perm, default_agent, risk, requires_approval = STEP_CONTRACTS[s.step_type]
            eff_agent = (s.agent or default_agent).strip()
            if eff_agent not in ALLOWED_WORKFLOW_AGENTS:
                raise PlanValidationError(
                    f"Disallowed workflow agent '{eff_agent}' in step '{s.step_id}'."
                )
            if eff_agent != default_agent:
                raise PlanValidationError(
                    f"Agent '{eff_agent}' is not authorized to execute step_type '{s.step_type}' (expected '{default_agent}')."
                )
            # Reject raw secret keys inside workflow params (must pass opaque credential_ref instead)
            for pk in s.params:
                pkl = str(pk).strip().lower()
                if pkl in _SENSITIVE_PARAM_KEYS:
                    raise PlanValidationError(
                        f"Raw credential field '{pk}' is forbidden in workflow params; use an opaque 'credential_ref' backed by SecretStore."
                    )

            has_perm = principal.has_scope(req_perm)
            if not has_perm and req_perm not in missing_perms:
                missing_perms.append(req_perm)

            plan_steps.append(
                PlanStep(
                    step_id=s.step_id,
                    objective=s.objective,
                    required_capabilities=[req_perm],
                    dependencies=list(s.dependencies),
                    assigned_agent_or_tool=eff_agent,
                    expected_result=f"{s.step_type} output",
                    verification_condition="completed without policy violation",
                    timeout_seconds=s.timeout_seconds,
                    risk_level=risk,
                    idempotent=not requires_approval,
                    max_retries=0,
                )
            )
            enriched.append(
                {
                    "step_id": s.step_id,
                    "objective": s.objective,
                    "step_type": s.step_type,
                    "agent": eff_agent,
                    "dependencies": list(s.dependencies),
                    "required_permission": req_perm,
                    "permission_granted": has_perm,
                    "risk_level": risk.value,
                    "requires_approval": requires_approval,
                    "timeout_seconds": s.timeout_seconds,
                }
            )

        # Reuse existing TaskPlanner DAG validator (cycles, unknown deps, depth, step limits)
        self._planner.validate_plan(plan_steps, check_registry=False)

        if check_permissions and missing_perms:
            raise PermissionError(
                f"Principal '{principal.owner_id}' lacks required granular permission(s): {missing_perms}."
            )

        # Compute parallel execution levels for preview
        by_id = {s.step_id: s for s in steps}
        done: set[str] = set()
        remaining = list(steps)
        batches: list[list[str]] = []
        while remaining:
            ready = [s.step_id for s in remaining if all(d in done for d in s.dependencies)]
            if not ready:
                raise PlanValidationError("DAG deadlock detected while computing execution batches.")
            batches.append(ready)
            done.update(ready)
            remaining = [by_id[s.step_id] for s in remaining if s.step_id not in done]

        return enriched, batches, missing_perms

    @staticmethod
    def compute_sensitive_action_hash(
        *,
        owner_id: str,
        task_id: str,
        run_id: str = "",
        step_id: str,
        step_type: str,
        action_payload: dict[str, Any],
    ) -> str:
        """Compute deterministic SHA-256 hash binding approval to user, task_id, run_id, activity, target, and exact content."""
        canonical_payload = {
            "owner_id": owner_id,
            "task_id": task_id,
            "run_id": run_id,
            "step_id": step_id,
            "step_type": step_type,
            "recipient": action_payload.get("recipient"),
            "subject": action_payload.get("subject"),
            "body": action_payload.get("body"),
            "attachments": sorted(str(a) for a in (action_payload.get("attachments") or [])),
            "form_url": action_payload.get("form_url"),
            "fields": {str(k): str(v) for k, v in sorted((action_payload.get("fields") or {}).items())},
            "target": action_payload.get("target") or action_payload.get("path") or action_payload.get("url"),
            "amount": action_payload.get("amount"),
        }
        raw = json.dumps(canonical_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _emit(
        self,
        *,
        run_id: str,
        owner_id: str,
        stage: str,
        event_type: str,
        status: str,
        task_id: str,
        trace_id: str,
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
                payload=_scrub_for_observability(payload or {}),
                stream_type="run",
                task_id=task_id,
                trace_id=trace_id,
                step_id=step_id,
            )
        except Exception as exc:
            logger.debug(f"Failed to emit workflow event: {exc}")

    def _record_span(
        self,
        *,
        trace_id: str,
        span_id: str,
        parent_span_id: str | None,
        owner_id: str,
        task_id: str,
        run_id: str,
        step_id: str | None,
        name: str,
        stage: str,
        status: str,
        duration_ms: float,
        error: str | None = None,
        attributes: dict[str, Any] | None = None,
        started_at: float | None = None,
        ended_at: float | None = None,
    ) -> None:
        clean_attrs = _scrub_for_observability(attributes or {})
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
                attributes=clean_attrs,
            )
        except Exception as exc:
            logger.debug(f"Failed to record metrics span: {exc}")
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
                attributes=clean_attrs,
                started_at=started_at,
                ended_at=ended_at,
            )
        except Exception as exc:
            logger.debug(f"Failed to persist execution span: {exc}")

    # --- Public Preview, Run, Approval, and Timeline APIs ---

    def preview_workflow(
        self,
        *,
        principal: Principal,
        request: WorkflowPlanRequest,
    ) -> dict[str, Any]:
        """Validate DAG and show exact execution plan, required permissions, and sensitive actions before running."""
        enriched, batches, missing_perms = self._validate_workflow_steps(
            request.steps, principal=principal, check_permissions=False
        )
        sensitive_steps = [
            {
                "step_id": s["step_id"],
                "step_type": s["step_type"],
                "objective": s["objective"],
                "required_permission": s["required_permission"],
                "risk_level": s["risk_level"],
                "requires_explicit_approval": True,
            }
            for s in enriched
            if s["requires_approval"]
        ]
        return {
            "objective": request.objective,
            "valid_dag": True,
            "steps": enriched,
            "execution_batches": batches,
            "sensitive_operations": sensitive_steps,
            "missing_permissions": missing_perms,
            "can_execute": len(missing_perms) == 0,
            "integrations": self.integration_status(),
        }

    def start_workflow(
        self,
        *,
        principal: Principal,
        request: WorkflowPlanRequest,
        request_id: str | None = None,
        trace_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Validate DAG & permissions, execute safe/parallel steps, and pause before any sensitive final action."""
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        run_id = new_run_id()
        tr_id = (trace_id or "").strip() or new_trace_id()
        sid = (request.session_id or "").strip() or f"sess_{uuid.uuid4().hex[:16]}"
        ts = now if now is not None else time.time()

        enriched, batches, _missing = self._validate_workflow_steps(
            request.steps, principal=principal, check_permissions=True
        )

        # Persist initial task + run in existing SQLite tables
        workflow_doc = {
            "kind": "phase4_workflow",
            "objective": request.objective,
            "steps": [s.model_dump(mode="json") for s in request.steps],
            "execution_batches": batches,
            "user_provided_data": dict(request.user_provided_data),
        }
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, owner_id, session_id, prompt, intent, state, risk_level,
                    requires_approval, approval_status, plan_json, results_json, error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'workflow', 'RUNNING', ?, ?, NULL, ?, '{}', NULL, ?, ?)
                """,
                (
                    task_id,
                    principal.owner_id,
                    sid,
                    request.objective,
                    "high" if any(s["requires_approval"] for s in enriched) else "medium",
                    1 if any(s["requires_approval"] for s in enriched) else 0,
                    json.dumps(_scrub_for_observability(workflow_doc), ensure_ascii=False, default=str),
                    ts,
                    ts,
                ),
            )
        self._db.create_task_run(
            run_id=run_id,
            task_id=task_id,
            owner_id=principal.owner_id,
            session_id=sid,
            trace_id=tr_id,
            status="RUNNING",
            started_at=ts,
        )

        with bind_log_context(request_id=req_id, trace_id=tr_id, task_id=task_id, run_id=run_id):
            self._emit(
                run_id=run_id,
                owner_id=principal.owner_id,
                stage="lifecycle",
                event_type="workflow_started",
                status="running",
                task_id=task_id,
                trace_id=tr_id,
                payload={"step_count": len(request.steps), "batches": batches},
            )
            return self._execute_dag_from_state(
                principal=principal,
                task_id=task_id,
                run_id=run_id,
                trace_id=tr_id,
                request_id=req_id,
                session_id=sid,
                steps=request.steps,
                user_provided_data=dict(request.user_provided_data),
                completed_results={},
                approved_step_ids=set(),
                now=ts,
            )

    def _prepare_sensitive_payload(
        self,
        *,
        principal: Principal,
        step: WorkflowStepSpec,
        user_provided_data: dict[str, str],
        completed_results: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build exact action payload & final-review preview for a sensitive step WITHOUT executing it."""
        params = dict(step.params)
        if step.step_type == "email_send":
            recipient = str(params.get("recipient") or "").strip()
            subject = str(params.get("subject") or "").strip()
            body = str(params.get("body") or "").strip()
            if not recipient or not subject:
                raise ValueError("email_send requires explicit 'recipient' and 'subject'.")
            action_payload = {
                "recipient": recipient,
                "subject": subject,
                "body": body,
                "attachments": list(params.get("attachments") or []),
                "credential_ref": params.get("credential_ref"),
            }
            review = {
                "action": "email_send",
                "recipient": recipient,
                "subject": subject,
                "body_preview": body[:600],
                "attachments": action_payload["attachments"],
            }
            return action_payload, review

        if step.step_type == "form_fill":
            form_url = validate_url(str(params.get("form_url") or ""))
            requested_fields = params.get("fields") if isinstance(params.get("fields"), dict) else {}
            if not requested_fields:
                raise ValueError("form_fill requires explicit 'fields' provided or approved by the user.")
            # Requirement #7: ONLY use values explicitly provided/approved in user_provided_data!
            verified_fields: dict[str, str] = {}
            for k, v in requested_fields.items():
                if k not in user_provided_data or str(user_provided_data[k]) != str(v):
                    raise PermissionError(
                        f"Form field '{k}' was not supplied or approved in user_provided_data; refusing fabricated value."
                    )
                verified_fields[str(k)] = str(v)
            # Prepare form first (detects SSRF / CAPTCHA / MFA without bypassing!)
            preview = self._form.prepare_form(
                owner_id=principal.owner_id,
                form_url=form_url,
                user_fields=verified_fields,
            )
            action_payload = {"form_url": form_url, "fields": verified_fields}
            review = {
                "action": "form_fill_submit",
                "form_url": form_url,
                "fields": _scrub_for_observability(verified_fields),
                "prepare_status": preview.get("status"),
            }
            return action_payload, review

        # file_upload / publish / purchase / delete -> always require explicit action-bound approval
        action_payload = {
            "target": params.get("target") or params.get("path") or params.get("url"),
            "amount": params.get("amount"),
            "body": params.get("summary") or params.get("content"),
        }
        review = {
            "action": step.step_type,
            "target": action_payload["target"],
            "amount": action_payload["amount"],
        }
        return action_payload, review

    def _run_step(
        self,
        *,
        principal: Principal,
        task_id: str,
        run_id: str,
        trace_id: str,
        request_id: str,
        session_id: str,
        step: WorkflowStepSpec,
        completed_results: dict[str, dict[str, Any]],
        user_provided_data: dict[str, str],
        approved_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        req_perm, eff_agent, risk, _req_apr = STEP_CONTRACTS[step.step_type]
        if not principal.has_scope(req_perm):
            raise PermissionError(f"Missing required permission '{req_perm}' for step '{step.step_id}'.")

        params = dict(step.params)
        if step.step_type in {"web_search", "web_read"}:
            query = str(params.get("query") or step.objective)
            urls = list(params.get("urls") or []) or ([str(params["url"])] if params.get("url") else None)
            if urls:
                for u in urls:
                    validate_url(u)
            if self._web_researcher is None:
                raise ConnectorUnavailableError("Web research connector is not wired into WorkflowAppManager.")
            out = self._web_researcher(query, urls)
            return {
                "success": True,
                "step_type": step.step_type,
                "agent": eff_agent,
                "trusted": False,
                "summary": str(out.get("summary") or "")[:2000],
                "sources": list(out.get("sources") or []),
            }

        if step.step_type == "organize":
            dep_summaries = []
            sources: list[dict[str, Any]] = []
            for dep_id in step.dependencies:
                dep_res = completed_results.get(dep_id, {})
                if dep_res.get("summary"):
                    dep_summaries.append(f"[{dep_id}] {dep_res['summary']}")
                for src in dep_res.get("sources") or []:
                    sources.append(src)
            return {
                "success": True,
                "step_type": "organize",
                "agent": eff_agent,
                "summary": f"Organized {len(step.dependencies)} upstream step(s): " + " | ".join(dep_summaries)[:1500],
                "sources": sources,
            }

        if step.step_type == "file_create":
            rel_path = str(params.get("path") or "")
            content = str(params.get("content") or "")
            outcome = self._tool_executor.execute(
                tool_name="workspace_write_file",
                arguments={"path": rel_path, "content": content},
                principal=principal,
                session_id=session_id,
                task_id=task_id,
                run_id=run_id,
                trace_id=trace_id,
                step_id=step.step_id,
                request_id=request_id,
                agent_id=eff_agent,
            )
            if not outcome.success:
                raise RuntimeError(outcome.error or "Failed to create file in workspace.")
            return {
                "success": True,
                "step_type": "file_create",
                "agent": eff_agent,
                "summary": f"Created/updated workspace file '{outcome.output.get('path')}'.",
                "file": outcome.output.get("path"),
                "artifact": outcome.artifact,
            }

        if step.step_type == "run_tests":
            outcome = self._tool_executor.execute(
                tool_name="sandbox_run_tests",
                arguments={
                    "cwd": str(params.get("cwd") or "."),
                    "command": list(params.get("command") or []),
                    "timeout_seconds": float(params.get("timeout_seconds") or step.timeout_seconds),
                    "reason": str(params.get("reason") or step.objective),
                },
                principal=principal,
                session_id=session_id,
                task_id=task_id,
                run_id=run_id,
                trace_id=trace_id,
                step_id=step.step_id,
                request_id=request_id,
                agent_id=eff_agent,
            )
            if not outcome.success or not outcome.output.get("passed"):
                raise RuntimeError(outcome.error or f"Tests failed (returncode={outcome.output.get('returncode')}).")
            return {
                "success": True,
                "step_type": "run_tests",
                "agent": eff_agent,
                "summary": f"Allowlisted tests passed: {outcome.output.get('command')}",
                "test_report": outcome.output,
            }

        if step.step_type == "email_read":
            msgs = self._email.read_messages(
                owner_id=principal.owner_id,
                query=str(params.get("query") or ""),
                limit=int(params.get("limit") or 5),
                credential_ref=params.get("credential_ref"),
            )
            inj_count = sum(1 for m in msgs if m.get("injection_detected"))
            return {
                "success": True,
                "step_type": "email_read",
                "agent": eff_agent,
                "trusted": False,
                "messages": msgs,
                "injection_warnings_count": inj_count,
                "summary": f"Read {len(msgs)} untrusted email(s) via {self._email.provider_name}.",
            }

        if step.step_type == "email_draft":
            draft = self._email.create_draft(
                owner_id=principal.owner_id,
                recipient=str(params.get("recipient") or ""),
                subject=str(params.get("subject") or ""),
                body=str(params.get("body") or ""),
                attachments=list(params.get("attachments") or []),
                credential_ref=params.get("credential_ref"),
            )
            return {
                "success": True,
                "step_type": "email_draft",
                "agent": eff_agent,
                "draft": draft,
                "summary": f"Prepared email draft to '{draft['recipient']}' (NOT sent).",
            }

        if step.step_type == "email_send":
            assert approved_payload is not None
            sent = self._email.send_message(
                owner_id=principal.owner_id,
                recipient=str(approved_payload["recipient"]),
                subject=str(approved_payload["subject"]),
                body=str(approved_payload["body"]),
                attachments=list(approved_payload.get("attachments") or []),
                credential_ref=approved_payload.get("credential_ref"),
            )
            return {
                "success": True,
                "step_type": "email_send",
                "agent": eff_agent,
                "sent": sent,
                "summary": f"Sent approved email to '{sent['recipient']}' (message_id={sent['message_id']}).",
            }

        if step.step_type == "form_fill":
            assert approved_payload is not None
            submitted = self._form.submit_form(
                owner_id=principal.owner_id,
                form_url=str(approved_payload["form_url"]),
                user_fields=dict(approved_payload["fields"]),
            )
            return {
                "success": True,
                "step_type": "form_fill",
                "agent": eff_agent,
                "submission": submitted,
                "summary": f"Submitted approved form to '{submitted['form_url']}' (submission_id={submitted['submission_id']}).",
            }

        raise ConnectorUnavailableError(
            f"External connector for sensitive action '{step.step_type}' is not configured."
        )

    def _execute_dag_from_state(
        self,
        *,
        principal: Principal,
        task_id: str,
        run_id: str,
        trace_id: str,
        request_id: str,
        session_id: str,
        steps: list[WorkflowStepSpec],
        user_provided_data: dict[str, str],
        completed_results: dict[str, dict[str, Any]],
        approved_step_ids: set[str],
        approved_payloads: dict[str, dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        approved_payloads = dict(approved_payloads or {})
        root_span_id = new_span_id()
        run_t0 = time.monotonic()
        run_started_at = now if now is not None else time.time()
        remaining = [s for s in steps if s.step_id not in completed_results]
        max_workers = max(1, self.max_parallel_steps)
        batch_idx = 0

        while remaining:
            ready_batch = [s for s in remaining if all(d in completed_results for d in s.dependencies)]
            if not ready_batch:
                return self._finish_workflow(
                    principal=principal,
                    task_id=task_id,
                    run_id=run_id,
                    trace_id=trace_id,
                    root_span_id=root_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    state="FAILED",
                    results=completed_results,
                    error="DAG deadlock: remaining steps have unsatisfied dependencies.",
                )

            # Check if ANY ready step requires explicit approval and is not yet approved
            for s in ready_batch:
                req_perm, eff_agent, risk, requires_approval = STEP_CONTRACTS[s.step_type]
                if requires_approval and s.step_id not in approved_step_ids:
                    try:
                        action_payload, review = self._prepare_sensitive_payload(
                            principal=principal,
                            step=s,
                            user_provided_data=user_provided_data,
                            completed_results=completed_results,
                        )
                    except (FormChallengeError, URLSecurityError, PermissionError, ValueError, ConnectorUnavailableError) as exc:
                        self._emit(
                            run_id=run_id,
                            owner_id=principal.owner_id,
                            stage="execution",
                            event_type="step_failed",
                            status="failed",
                            task_id=task_id,
                            trace_id=trace_id,
                            step_id=s.step_id,
                            agent_id=eff_agent,
                            payload={"step_type": s.step_type, "error": str(exc)},
                        )
                        completed_results[s.step_id] = {
                            "success": False,
                            "step_type": s.step_type,
                            "error": str(exc),
                        }
                        return self._finish_workflow(
                            principal=principal,
                            task_id=task_id,
                            run_id=run_id,
                            trace_id=trace_id,
                            root_span_id=root_span_id,
                            run_t0=run_t0,
                            run_started_at=run_started_at,
                            state="FAILED",
                            results=completed_results,
                            error=str(exc),
                        )

                    ts = now if now is not None else time.time()
                    approval_id = f"apr_{uuid.uuid4().hex[:14]}"
                    params_hash = self.compute_sensitive_action_hash(
                        owner_id=principal.owner_id,
                        task_id=task_id,
                        run_id=run_id,
                        step_id=s.step_id,
                        step_type=s.step_type,
                        action_payload=action_payload,
                    )
                    expires_at = ts + self.approval_ttl_seconds
                    frozen_approval_doc = {
                        "step_id": s.step_id,
                        "step_type": s.step_type,
                        "run_id": run_id,
                        "trace_id": trace_id,
                        "action_payload": action_payload,
                        "review": review,
                    }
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
                                principal.owner_id,
                                session_id,
                                f"{s.step_type}:{s.step_id}",
                                req_perm,
                                params_hash,
                                json.dumps(frozen_approval_doc, ensure_ascii=False, default=str),
                                risk.value,
                                f"Explicit approval required before final action '{s.step_type}' on step '{s.step_id}'.",
                                expires_at,
                                ts,
                                ts,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE tasks
                            SET state = 'WAITING_FOR_APPROVAL', approval_status = 'pending',
                                results_json = ?, updated_at = ?
                            WHERE task_id = ?
                            """,
                            (json.dumps(_scrub_for_observability(completed_results), ensure_ascii=False, default=str), ts, task_id),
                        )
                    self._db.update_task_run(run_id, status="WAITING_FOR_APPROVAL")
                    self._emit(
                        run_id=run_id,
                        owner_id=principal.owner_id,
                        stage="decision",
                        event_type="approval_requested",
                        status="waiting_for_approval",
                        task_id=task_id,
                        trace_id=trace_id,
                        step_id=s.step_id,
                        agent_id=eff_agent,
                        payload={
                            "approval_id": approval_id,
                            "step_type": s.step_type,
                            "params_hash": params_hash,
                            "expires_at": expires_at,
                            "review": review,
                        },
                    )
                    self._db.record_audit(
                        "workflow_approval_requested",
                        "pending",
                        owner_id=principal.owner_id,
                        request_id=request_id,
                        resource=f"{task_id}:{s.step_id}",
                        details={"approval_id": approval_id, "step_type": s.step_type, "params_hash": params_hash},
                    )
                    return {
                        "task_id": task_id,
                        "run_id": run_id,
                        "trace_id": trace_id,
                        "state": "WAITING_FOR_APPROVAL",
                        "pending_approval": {
                            "approval_id": approval_id,
                            "step_id": s.step_id,
                            "step_type": s.step_type,
                            "params_hash": params_hash,
                            "expires_at": expires_at,
                            "review": review,
                        },
                        "results": completed_results,
                        "sources": self._collect_sources(completed_results),
                        "files": self._collect_files(completed_results),
                    }

            batch_idx += 1
            cur_batch_idx = batch_idx

            def _exec_one(step: WorkflowStepSpec) -> tuple[WorkflowStepSpec, dict[str, Any], str | None]:
                with bind_log_context(request_id=request_id, trace_id=trace_id, task_id=task_id, run_id=run_id):
                    _p, eff_agent, _r, _a = STEP_CONTRACTS[step.step_type]
                    sp_id = new_span_id()
                    t0 = time.monotonic()
                    st = time.time()
                    self._emit(
                        run_id=run_id,
                        owner_id=principal.owner_id,
                        stage="execution",
                        event_type="step_started",
                        status="running",
                        task_id=task_id,
                        trace_id=trace_id,
                        step_id=step.step_id,
                        agent_id=eff_agent,
                        payload={"step_type": step.step_type, "batch_index": cur_batch_idx},
                    )
                    try:
                        res = self._run_step(
                            principal=principal,
                            task_id=task_id,
                            run_id=run_id,
                            trace_id=trace_id,
                            request_id=request_id,
                            session_id=session_id,
                            step=step,
                            completed_results=completed_results,
                            user_provided_data=user_provided_data,
                            approved_payload=approved_payloads.get(step.step_id),
                        )
                        dur = round((time.monotonic() - t0) * 1000.0, 2)
                        res["batch_index"] = cur_batch_idx
                        res["duration_ms"] = dur
                        self._record_span(
                            trace_id=trace_id,
                            span_id=sp_id,
                            parent_span_id=root_span_id,
                            owner_id=principal.owner_id,
                            task_id=task_id,
                            run_id=run_id,
                            step_id=step.step_id,
                            name=f"workflow.{step.step_type}",
                            stage="execution",
                            status="ok",
                            duration_ms=dur,
                            attributes={"agent": eff_agent, "batch_index": cur_batch_idx},
                            started_at=st,
                            ended_at=time.time(),
                        )
                        self._emit(
                            run_id=run_id,
                            owner_id=principal.owner_id,
                            stage="execution",
                            event_type="step_completed",
                            status="completed",
                            task_id=task_id,
                            trace_id=trace_id,
                            step_id=step.step_id,
                            agent_id=eff_agent,
                            payload={"step_type": step.step_type, "batch_index": cur_batch_idx, "duration_ms": dur},
                        )
                        return step, res, None
                    except Exception as exc:
                        dur = round((time.monotonic() - t0) * 1000.0, 2)
                        clean_err, _ = sanitize_memory_text(str(exc))
                        self._record_span(
                            trace_id=trace_id,
                            span_id=sp_id,
                            parent_span_id=root_span_id,
                            owner_id=principal.owner_id,
                            task_id=task_id,
                            run_id=run_id,
                            step_id=step.step_id,
                            name=f"workflow.{step.step_type}",
                            stage="execution",
                            status="error",
                            duration_ms=dur,
                            error=clean_err,
                            attributes={"agent": eff_agent, "batch_index": cur_batch_idx},
                            started_at=st,
                            ended_at=time.time(),
                        )
                        self._emit(
                            run_id=run_id,
                            owner_id=principal.owner_id,
                            stage="execution",
                            event_type="step_failed",
                            status="failed",
                            task_id=task_id,
                            trace_id=trace_id,
                            step_id=step.step_id,
                            agent_id=eff_agent,
                            payload={"step_type": step.step_type, "error": clean_err[:300], "duration_ms": dur},
                        )
                        return step, {"success": False, "step_type": step.step_type, "error": clean_err, "batch_index": cur_batch_idx}, clean_err

            if len(ready_batch) > 1 and max_workers > 1:
                with ThreadPoolExecutor(max_workers=min(len(ready_batch), max_workers)) as pool:
                    batch_out = list(pool.map(_exec_one, ready_batch))
            else:
                batch_out = [_exec_one(s) for s in ready_batch]

            batch_error: str | None = None
            for step, res, err in batch_out:
                completed_results[step.step_id] = res
                if err and batch_error is None:
                    batch_error = err

            if batch_error is not None:
                return self._finish_workflow(
                    principal=principal,
                    task_id=task_id,
                    run_id=run_id,
                    trace_id=trace_id,
                    root_span_id=root_span_id,
                    run_t0=run_t0,
                    run_started_at=run_started_at,
                    state="FAILED",
                    results=completed_results,
                    error=batch_error,
                )

            done_ids = {s.step_id for s in ready_batch}
            remaining = [s for s in remaining if s.step_id not in done_ids]

        return self._finish_workflow(
            principal=principal,
            task_id=task_id,
            run_id=run_id,
            trace_id=trace_id,
            root_span_id=root_span_id,
            run_t0=run_t0,
            run_started_at=run_started_at,
            state="COMPLETED",
            results=completed_results,
            error=None,
        )

    def decide_workflow_approval(
        self,
        *,
        principal: Principal,
        task_id: str,
        approval_id: str,
        decision: Literal["approve", "reject"],
        request_id: str | None = None,
        override_payload: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Atomically verify owner, expiry, and exact SHA-256 content/recipient hash before resuming workflow."""
        ts = now if now is not None else time.time()
        req_id = request_id or f"req_{uuid.uuid4().hex[:12]}"
        # Agents/workers MUST NEVER self-approve or elevate their own permissions
        fp_low = (principal.token_fingerprint or "").strip().lower()
        if fp_low.startswith(("agent", "self_approval", "job_worker", "system_internal")):
            raise PermissionError("Agents and background workers cannot approve their own sensitive actions.")

        with self._db.write_transaction() as conn:
            task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task_row is None:
                raise KeyError(f"Workflow task '{task_id}' not found.")
            if str(task_row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Workflow task belongs to a different principal.")

            apr_row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ? AND task_id = ?",
                (approval_id, task_id),
            ).fetchone()
            if apr_row is None:
                raise KeyError(f"Approval '{approval_id}' not found for task '{task_id}'.")
            if str(apr_row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Approval belongs to a different principal.")
            if apr_row["status"] != "pending":
                raise ValueError(f"Approval '{approval_id}' is no longer pending (status={apr_row['status']}).")

            frozen_doc = json.loads(apr_row["plan_json"] or "{}")
            step_id = str(frozen_doc["step_id"])
            step_type = str(frozen_doc["step_type"])
            run_id = str(frozen_doc["run_id"])
            trace_id = str(frozen_doc["trace_id"])
            stored_payload = dict(frozen_doc.get("action_payload") or {})

            # 1. Expiration check
            if float(apr_row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE approvals SET status = 'expired', updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                    (ts, approval_id),
                )
                conn.execute(
                    "UPDATE tasks SET state = 'CANCELLED', approval_status = 'expired', error = ?, updated_at = ? WHERE task_id = ?",
                    ("Approval expired before decision.", ts, task_id),
                )
                expired = True
                tampered = False
            else:
                expired = False
                # 2. Integrity hash check against exact content + recipient/URL (rejects ANY mutation!)
                candidate_payload = dict(override_payload) if override_payload is not None else stored_payload
                recomputed = self.compute_sensitive_action_hash(
                    owner_id=principal.owner_id,
                    task_id=task_id,
                    run_id=run_id,
                    step_id=step_id,
                    step_type=step_type,
                    action_payload=candidate_payload,
                )
                tampered = not hmac.compare_digest(recomputed, str(apr_row["params_hash"]))
                if tampered:
                    conn.execute(
                        "UPDATE approvals SET status = 'invalidated', updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                        (ts, approval_id),
                    )
                    conn.execute(
                        "UPDATE tasks SET state = 'CANCELLED', approval_status = 'invalidated', error = ?, updated_at = ? WHERE task_id = ?",
                        ("Approval invalidated: content, recipient, or target changed after approval request.", ts, task_id),
                    )
                elif decision == "reject":
                    cur = conn.execute(
                        "UPDATE approvals SET status = 'rejected', decided_at = ?, decided_by = ?, updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                        (ts, principal.owner_id, ts, approval_id),
                    )
                    if cur.rowcount != 1:
                        raise ValueError("Approval was already decided concurrently.")
                    conn.execute(
                        "UPDATE tasks SET state = 'CANCELLED', approval_status = 'rejected', error = 'Rejected by user.', updated_at = ? WHERE task_id = ?",
                        (ts, task_id),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE approvals SET status = 'consumed', decided_at = ?, decided_by = ?, updated_at = ? WHERE approval_id = ? AND status = 'pending'",
                        (ts, principal.owner_id, ts, approval_id),
                    )
                    if cur.rowcount != 1:
                        raise ValueError("Approval was already consumed concurrently.")
                    conn.execute(
                        "UPDATE tasks SET state = 'RUNNING', approval_status = 'approved', updated_at = ? WHERE task_id = ?",
                        (ts, task_id),
                    )

            workflow_doc = json.loads(task_row["plan_json"] or "{}")
            completed_results = json.loads(task_row["results_json"] or "{}")
            session_id = str(task_row["session_id"])

        if expired:
            self._db.update_task_run(run_id, status="CANCELLED", error="Approval expired before decision.")
            self._db.record_audit("workflow_approval_expired", "expired", owner_id=principal.owner_id, request_id=req_id, resource=approval_id)
            raise ValueError(f"Approval '{approval_id}' has expired and cannot be executed.")
        if tampered:
            self._db.update_task_run(run_id, status="CANCELLED", error="Approval invalidated due to content/recipient mismatch.")
            self._db.record_audit("workflow_approval_invalidated", "invalidated", owner_id=principal.owner_id, request_id=req_id, resource=approval_id)
            raise ValueError(
                f"Approval '{approval_id}' invalidated: action content, recipient, or target changed since approval was requested."
            )
        if decision == "reject":
            self._db.update_task_run(run_id, status="CANCELLED", error="Rejected by user.")
            self._emit(
                run_id=run_id,
                owner_id=principal.owner_id,
                stage="decision",
                event_type="run_cancelled",
                status="cancelled",
                task_id=task_id,
                trace_id=trace_id,
                step_id=step_id,
                payload={"approval_id": approval_id, "decision": "reject"},
            )
            return {"task_id": task_id, "run_id": run_id, "trace_id": trace_id, "state": "CANCELLED", "approval_status": "rejected"}

        steps = [WorkflowStepSpec.model_validate(s) for s in workflow_doc.get("steps", [])]
        user_data = dict(workflow_doc.get("user_provided_data") or {})
        self._db.record_audit("workflow_approval_consumed", "approved", owner_id=principal.owner_id, request_id=req_id, resource=approval_id)

        return self._execute_dag_from_state(
            principal=principal,
            task_id=task_id,
            run_id=run_id,
            trace_id=trace_id,
            request_id=req_id,
            session_id=session_id,
            steps=steps,
            user_provided_data=user_data,
            completed_results=completed_results,
            approved_step_ids={step_id},
            approved_payloads={step_id: stored_payload},
            now=ts,
        )

    def get_workflow_timeline(self, owner_id: str, task_id: str) -> dict[str, Any] | None:
        """Return grounded timeline, step results, errors, sources, files, and approvals directly from DB + EventBus."""
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            if str(row["owner_id"]) != owner_id:
                raise OwnershipError("Workflow task belongs to a different principal.")
            apr_rows = conn.execute(
                "SELECT approval_id, action_name, capability, risk_level, status, params_hash, expires_at, decided_at FROM approvals WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()

        runs = self._db.list_task_runs(owner_id, task_id=task_id)
        latest_run = runs[0] if runs else None
        events = self._event_bus.get_history(owner_id, latest_run["run_id"]) if latest_run else []
        trace = self._db.get_trace(owner_id, latest_run["trace_id"]) if latest_run else None
        results = json.loads(row["results_json"] or "{}")
        arts = self._artifacts.list_for_owner(owner_id, task_id=task_id)

        errors = {
            sid: res.get("error")
            for sid, res in results.items()
            if isinstance(res, dict) and res.get("error")
        }
        return {
            "task_id": task_id,
            "run_id": latest_run["run_id"] if latest_run else None,
            "trace_id": latest_run["trace_id"] if latest_run else None,
            "state": row["state"],
            "error": row["error"],
            "results": results,
            "errors": errors,
            "sources": self._collect_sources(results),
            "files": self._collect_files(results),
            "artifacts": arts,
            "approvals": [dict(a) for a in apr_rows],
            "timeline": events,
            "spans": trace["spans"] if trace else [],
        }

    def _finish_workflow(
        self,
        *,
        principal: Principal,
        task_id: str,
        run_id: str,
        trace_id: str,
        root_span_id: str,
        run_t0: float,
        run_started_at: float,
        state: str,
        results: dict[str, dict[str, Any]],
        error: str | None,
    ) -> dict[str, Any]:
        now = time.time()
        dur_ms = round((time.monotonic() - run_t0) * 1000.0, 2)
        clean_results = _scrub_for_observability(results)
        clean_err = sanitize_memory_text(error)[0] if error else None
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE tasks SET state = ?, results_json = ?, error = ?, updated_at = ?
                WHERE task_id = ? AND state != 'CANCELLED'
                """,
                (state, json.dumps(clean_results, ensure_ascii=False, default=str), clean_err, now, task_id),
            )
        self._db.update_task_run(run_id, status=state, error=clean_err, ended_at=now)
        self._record_span(
            trace_id=trace_id,
            span_id=root_span_id,
            parent_span_id=None,
            owner_id=principal.owner_id,
            task_id=task_id,
            run_id=run_id,
            step_id=None,
            name="workflow.run",
            stage="lifecycle",
            status="ok" if state == "COMPLETED" else "error",
            duration_ms=dur_ms,
            error=clean_err,
            attributes={"state": state},
            started_at=run_started_at,
            ended_at=now,
        )
        self._emit(
            run_id=run_id,
            owner_id=principal.owner_id,
            stage="lifecycle",
            event_type="run_completed" if state == "COMPLETED" else "run_failed",
            status=state.lower(),
            task_id=task_id,
            trace_id=trace_id,
            payload={"state": state, "duration_ms": dur_ms, "error": clean_err},
        )
        logger.info(
            "workflow_finished",
            extra={"trace_id": trace_id, "task_id": task_id, "run_id": run_id, "fields": {"state": state, "duration_ms": dur_ms}},
        )
        return {
            "task_id": task_id,
            "run_id": run_id,
            "trace_id": trace_id,
            "state": state,
            "error": clean_err,
            "results": clean_results,
            "sources": self._collect_sources(clean_results),
            "files": self._collect_files(clean_results),
        }

    @staticmethod
    def _collect_sources(results: dict[str, Any]) -> list[dict[str, Any]]:
        sources: list[dict[str, Any]] = []
        seen: set[str] = set()
        for res in results.values():
            if not isinstance(res, dict):
                continue
            for src in res.get("sources") or []:
                if isinstance(src, dict):
                    u = str(src.get("url") or "")
                    if u and u not in seen:
                        seen.add(u)
                        sources.append(src)
        return sources

    @staticmethod
    def _collect_files(results: dict[str, Any]) -> list[str]:
        files: list[str] = []
        for res in results.values():
            if isinstance(res, dict) and res.get("file"):
                files.append(str(res["file"]))
        return files


workflow_manager = WorkflowAppManager()
