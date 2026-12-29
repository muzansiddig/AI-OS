"""Unified Owner-Delegated Desktop Automation Controller with CAS E-Stop, DB Permissions, and Full Auditability.

Architecture Invariants:
- Reuses AI-OS Database, ArtifactManager, ExecutionEventBus, MetricsRegistry, and URLSecurityValidator
  (NO parallel Orchestrator, NO duplicate Job Queue, NO Temporal/Redis/Kafka).
- Desktop session_id is strictly independent from chat/app session_id.
- Transition to ACTIVE is ONLY possible from APPROVED after human owner verification, non-expired TTL,
  and intact SHA-256 plan_digest.
- E-Stop (`emergency_stop`) runs on a lock-free fast path relative to in-flight actions:
  signals local stop Event -> cancels pending backend inputs -> stops remote handles ->
  atomically CAS-locks DB state to STOPPED with lease_version++ -> revokes permissions.
- Late results NEVER overwrite STOPPED back to ACTIVE or COMPLETED.
"""

from __future__ import annotations

import hmac
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.artifacts.manager import ArtifactManager, artifacts as default_artifacts
from app.desktop.backend import (
    DesktopBackend,
    DesktopInputCancelledError,
    UnconfiguredDesktopBackend,
    WindowInfo,
)
from app.memory.session import OwnershipError
from app.observability.event_bus import ExecutionEventBus, execution_event_bus as default_event_bus
from app.observability.metrics import MetricsRegistry, metrics as default_metrics, new_span_id, new_trace_id
from app.security.auth import Principal
from app.security.desktop_permissions import (
    ACTION_TO_PERMISSION,
    ACTION_TO_SENSITIVE_KIND,
    DESKTOP_PERMISSIONS,
    READ_ONLY_RESEARCH_ACTIONS,
    READ_ONLY_RESEARCH_PERMISSIONS,
    SENSITIVE_EXTERNAL_ACTIONS,
    TERMINAL_DESKTOP_STATES,
    DesktopSessionState,
    assert_human_approver,
    compute_desktop_approval_digest,
    compute_sensitive_action_digest,
    is_forbidden_app,
    is_forbidden_hotkey,
    is_sensitive_ui_element,
    is_sensitive_window_or_challenge,
    redact_desktop_text,
    validate_requested_permissions,
)
from app.security.url_validator import URLSecurityError, validate_url
from app.security.workspace_jail import WorkspaceJail, normalize_owner_id
from app.storage.database import Database, db as default_db
from app.workspace import WORKSPACE


# --- Validated Request Schemas ---


class DesktopSessionCreateRequest(BaseModel):
    task_id: str = Field(..., min_length=2, max_length=128)
    run_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)
    step_id: str | None = Field(default=None, max_length=128)
    allowed_apps: list[str] = Field(..., min_length=1, max_length=16)
    allowed_domains: list[str] = Field(default_factory=list, max_length=32)
    allowed_actions: list[str] = Field(..., min_length=1, max_length=18)
    plan_steps: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    ttl_seconds: float = Field(default=300.0, ge=5.0, le=3600.0)
    max_actions: int = Field(default=30, ge=1, le=200)
    session_mode: Literal["strict_scoped", "read_only_research"] = "strict_scoped"


class DesktopSessionApproveRequest(BaseModel):
    plan_digest: str = Field(..., min_length=16, max_length=128)
    allow_full_screenshot: bool = False
    approval_source: str = Field(default="ui_authenticated", min_length=2, max_length=64)
    approval_location: str = Field(default="local_console", max_length=128)


class DesktopActionRequest(BaseModel):
    action: str = Field(..., min_length=2, max_length=64)
    step_id: str | None = Field(default=None, max_length=128)
    window_id: str | None = Field(default=None, max_length=128)
    expected_window_id: str | None = Field(default=None, max_length=128)
    app_name: str | None = Field(default=None, max_length=128)
    element_id: str | None = Field(default=None, max_length=128)
    coords: list[int] | None = Field(default=None, min_length=2, max_length=2)
    text: str | None = Field(default=None, max_length=4000)
    keys: list[str] | None = Field(default=None, max_length=8)
    direction: str | None = Field(default=None, max_length=16)
    amount: int = Field(default=1, ge=1, le=50)
    url: str | None = Field(default=None, max_length=2048)
    region: dict[str, int] | None = None
    workspace_path: str | None = Field(default=None, max_length=512)
    sensitive_action_kind: str | None = Field(default=None, max_length=64)
    sensitive_approval_id: str | None = Field(default=None, max_length=128)


class SensitiveActionApprovalRequest(BaseModel):
    action_kind: str = Field(..., min_length=2, max_length=64)
    target_resource: str = Field(..., min_length=1, max_length=512)
    content_summary: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: float = Field(default=180.0, ge=5.0, le=900.0)


class SensitiveActionDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(approve|reject)$")


class DesktopStopRequest(BaseModel):
    reason: str = Field(default="emergency_stop_by_owner", min_length=1, max_length=256)


def _domain_matches_allowlist(hostname: str, allowed_domains: list[str]) -> bool:
    if not allowed_domains:
        return False
    host = hostname.strip().lower().rstrip(".")
    for entry in allowed_domains:
        pat = str(entry).strip().lower().rstrip(".")
        if not pat:
            continue
        if pat.startswith("*."):
            sfx = pat[1:]
            if host.endswith(sfx) and len(host) > len(sfx):
                return True
        elif host == pat:
            return True
    return False


class DesktopAutomationController:
    """Unified owner-authorized desktop session & execution controller with sub-millisecond E-Stop."""

    def __init__(
        self,
        *,
        backend: DesktopBackend | None = None,
        database: Database | None = None,
        artifact_mgr: ArtifactManager | None = None,
        event_bus: ExecutionEventBus | None = None,
        metrics_registry: MetricsRegistry | None = None,
        workspace_root: Path | None = None,
    ) -> None:
        self._backend: DesktopBackend = backend or UnconfiguredDesktopBackend()
        self._db: Database = database or default_db
        self._artifacts: ArtifactManager = artifact_mgr or (
            default_artifacts if (database is None or database is default_db) else ArtifactManager(database=self._db)
        )
        if event_bus is not None:
            self._event_bus = event_bus
        elif database is None or database is default_db:
            self._event_bus = default_event_bus
        else:
            self._event_bus = ExecutionEventBus(database=self._db)
        self._metrics: MetricsRegistry = metrics_registry or default_metrics
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)

        # Lock-free relative to action execution: E-Stop NEVER blocks waiting for a stuck step!
        self._ctrl_lock = threading.Lock()
        self._stop_events: dict[str, threading.Event] = {}
        self._locked_window_ids: dict[str, str] = {}

    @property
    def backend(self) -> DesktopBackend:
        return self._backend

    def capabilities(self) -> dict[str, Any]:
        return self._backend.capabilities().to_dict()

    def is_session_stopped(self, session_id: str) -> bool:
        with self._ctrl_lock:
            ev = self._stop_events.get(session_id)
            if ev is not None and ev.is_set():
                return True
        with self._db.connection() as conn:
            row = conn.execute("SELECT state FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
        return row is not None and str(row["state"]) in TERMINAL_DESKTOP_STATES

    def _get_or_create_stop_event(self, session_id: str) -> threading.Event:
        with self._ctrl_lock:
            ev = self._stop_events.get(session_id)
            if ev is None:
                ev = threading.Event()
                self._stop_events[session_id] = ev
            return ev

    def _refresh_active_metric(self) -> None:
        try:
            with self._db.connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) AS c FROM desktop_sessions WHERE state = ?",
                    (DesktopSessionState.ACTIVE.value,),
                ).fetchone()
            self._metrics.set_desktop_active_sessions(int(row["c"]) if row else 0)
        except Exception:
            pass

    def _emit_desktop_event(
        self,
        *,
        session: dict[str, Any],
        event_type: str,
        status: str,
        span_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        safe_payload: dict[str, Any] = {}
        for k, v in (payload or {}).items():
            kl = str(k).lower()
            if any(bad in kl for bad in ("password", "secret", "cookie", "token", "clipboard_text", "raw_text")):
                safe_payload[k] = "[REDACTED]"
            elif isinstance(v, str):
                safe_payload[k] = redact_desktop_text(v)[:400]
            else:
                safe_payload[k] = v
        try:
            self._event_bus.emit(
                run_id=str(session["run_id"]),
                owner_id=str(session["owner_id"]),
                stage="desktop",
                event_type=event_type,
                status=status,
                agent_id="desktop_controller",
                payload=safe_payload,
                stream_type="desktop",
                task_id=str(session["task_id"]),
                trace_id=str(session["trace_id"]),
                span_id=span_id or new_span_id(),
                session_id=str(session["session_id"]),
            )
        except Exception:
            pass

    def _load_session_row(self, session_id: str, owner_id: str) -> dict[str, Any]:
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(f"Desktop session '{session_id}' not found.")
        data = dict(row)
        if str(data["owner_id"]) != owner_id:
            raise OwnershipError("Desktop session belongs to a different principal.")
        data["allowed_apps"] = json.loads(data.get("allowed_apps_json") or "[]")
        data["allowed_domains"] = json.loads(data.get("allowed_domains_json") or "[]")
        data["allowed_actions"] = json.loads(data.get("allowed_actions_json") or "[]")
        data["plan_steps"] = json.loads(data.get("plan_json") or "[]")
        return data

    def _format_session_view(self, session: dict[str, Any], *, include_steps: bool = True, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        remaining = max(0.0, round(float(session["expires_at"]) - ts, 2))
        view: dict[str, Any] = {
            "session_id": session["session_id"],
            "task_id": session["task_id"],
            "run_id": session["run_id"],
            "trace_id": session["trace_id"],
            "step_id": session.get("step_id"),
            "owner_id": session["owner_id"],
            "state": session["state"],
            "approval_status": session["approval_status"],
            "approved_by": session.get("approved_by"),
            "approved_at": session.get("approved_at"),
            "approval_source": session.get("approval_source"),
            "approval_location": session.get("approval_location"),
            "plan_digest": session["plan_digest"],
            "session_mode": session.get("session_mode") or "strict_scoped",
            "allowed_apps": list(session["allowed_apps"]),
            "allowed_domains": list(session["allowed_domains"]),
            "allowed_actions": list(session["allowed_actions"]),
            "allow_full_screenshot": bool(session.get("allow_full_screenshot")),
            "active_app": session.get("active_app"),
            "active_window_id": session.get("active_window_id"),
            "active_window_title": session.get("active_window_title"),
            "actions_executed": int(session.get("actions_executed") or 0),
            "max_actions": int(session.get("max_actions") or 50),
            "expires_at": float(session["expires_at"]),
            "remaining_ttl_seconds": remaining,
            "started_at": session.get("started_at"),
            "stopped_at": session.get("stopped_at"),
            "stop_reason": session.get("stop_reason"),
            "failure_reason": session.get("failure_reason"),
            "lease_version": int(session.get("lease_version") or 1),
            "created_at": session["created_at"],
            "updated_at": session["updated_at"],
        }
        if include_steps:
            with self._db.connection() as conn:
                step_rows = conn.execute(
                    """
                    SELECT step_record_id, span_id, step_id, action, permission_used, app_name,
                           window_id, window_title, target_identifier, status,
                           before_artifact_id, after_artifact_id, duration_ms,
                           failure_or_stop_reason, created_at
                    FROM desktop_action_steps
                    WHERE session_id = ?
                    ORDER BY created_at ASC
                    LIMIT 100
                    """,
                    (session["session_id"],),
                ).fetchall()
                perm_rows = conn.execute(
                    """
                    SELECT permission_id, permission, scope_type, scope_value, status, expires_at
                    FROM desktop_permissions
                    WHERE session_id = ?
                    ORDER BY created_at ASC
                    """,
                    (session["session_id"],),
                ).fetchall()
            steps = []
            allow_shot = bool(session.get("allow_full_screenshot"))
            for r in step_rows:
                item = dict(r)
                # Never expose full screenshot artifact links in UI view unless user explicitly opted in
                if not allow_shot:
                    item["before_artifact_id"] = None
                    item["after_artifact_id"] = None
                steps.append(item)
            view["steps"] = steps
            view["permissions"] = [dict(p) for p in perm_rows]
        return view

    # ------------------------------------------------------------------
    # Session Lifecycle: Create -> Approve -> Activate -> Pause/Resume -> Stop/Revoke
    # ------------------------------------------------------------------

    def create_session(
        self,
        *,
        principal: Principal,
        request: DesktopSessionCreateRequest,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Create a PENDING_APPROVAL desktop session with pending DB permissions (NEVER active by default)."""
        ts = now if now is not None else time.time()
        allowed_perms = validate_requested_permissions(request.allowed_actions)
        cleaned_apps: list[str] = []
        for raw_app in request.allowed_apps:
            app_norm = str(raw_app).strip().lower()
            if not app_norm:
                continue
            if is_forbidden_app(app_norm):
                raise PermissionError(
                    f"Application '{raw_app}' is a protected system/security/credential app and cannot be automated."
                )
            if app_norm not in cleaned_apps:
                cleaned_apps.append(app_norm)
        if not cleaned_apps:
            raise ValueError("At least one allowed application must be specified.")

        cleaned_domains: list[str] = []
        for raw_dom in request.allowed_domains:
            dom = str(raw_dom).strip().lower().rstrip(".")
            if not dom:
                continue
            if dom == "*" and request.session_mode == "read_only_research":
                if "*" not in cleaned_domains:
                    cleaned_domains.append("*")
                continue
            # Reject localhost/private/internal domains in desktop browser allowlist
            probe_host = dom[2:] if dom.startswith("*.") else dom
            validate_url(f"https://{probe_host}/", resolver=lambda _h: ["93.184.216.34"])
            if dom not in cleaned_domains:
                cleaned_domains.append(dom)

        if request.session_mode == "read_only_research":
            bad_apps = [a for a in cleaned_apps if a not in {"browser", "chrome", "msedge", "firefox"}]
            if bad_apps:
                raise ValueError(
                    f"read_only_research mode only permits browser apps, not {bad_apps}."
                )
            bad_perms = [p for p in allowed_perms if p not in READ_ONLY_RESEARCH_PERMISSIONS]
            if bad_perms:
                raise PermissionError(
                    f"read_only_research mode forbids interactive/write permissions: {bad_perms}."
                )

        session_id = f"dsess_{uuid.uuid4().hex[:12]}"
        run_id = (request.run_id or "").strip() or f"run_{uuid.uuid4().hex[:14]}"
        trace_id = (request.trace_id or "").strip() or new_trace_id()
        expires_at = round(ts + float(request.ttl_seconds), 3)
        plan_digest = compute_desktop_approval_digest(
            owner_id=principal.owner_id,
            task_id=request.task_id,
            run_id=run_id,
            allowed_apps=cleaned_apps,
            allowed_domains=cleaned_domains,
            allowed_actions=allowed_perms,
            expires_at=expires_at,
            plan_steps=request.plan_steps,
            session_mode=request.session_mode,
        )

        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO desktop_sessions (
                    session_id, task_id, run_id, trace_id, step_id, owner_id,
                    allowed_apps_json, allowed_domains_json, allowed_actions_json,
                    plan_json, plan_digest, approval_status, allow_full_screenshot,
                    max_actions, actions_executed, state, expires_at, lease_version,
                    created_at, updated_at, session_mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, 0, ?, ?, 1, ?, ?, ?)
                """,
                (
                    session_id,
                    request.task_id,
                    run_id,
                    trace_id,
                    request.step_id,
                    principal.owner_id,
                    json.dumps(cleaned_apps),
                    json.dumps(cleaned_domains),
                    json.dumps(allowed_perms),
                    json.dumps(request.plan_steps, ensure_ascii=False, default=str),
                    plan_digest,
                    int(request.max_actions),
                    DesktopSessionState.PENDING_APPROVAL.value,
                    expires_at,
                    ts,
                    ts,
                    request.session_mode,
                ),
            )
            # Persist EVERY requested permission independently as 'pending' (disabled by default!)
            for perm in allowed_perms:
                if perm.startswith("browser.") and (cleaned_domains or request.session_mode == "read_only_research"):
                    dom_targets = cleaned_domains if cleaned_domains else ["*"]
                    for dom in dom_targets:
                        conn.execute(
                            """
                            INSERT INTO desktop_permissions (
                                permission_id, owner_id, session_id, permission,
                                scope_type, scope_value, status, expires_at, created_at
                            ) VALUES (?, ?, ?, ?, 'domain', ?, 'pending', ?, ?)
                            """,
                            (f"dperm_{uuid.uuid4().hex[:10]}", principal.owner_id, session_id, perm, dom, expires_at, ts),
                        )
                elif perm == "desktop.file.choose":
                    conn.execute(
                        """
                        INSERT INTO desktop_permissions (
                            permission_id, owner_id, session_id, permission,
                            scope_type, scope_value, status, expires_at, created_at
                        ) VALUES (?, ?, ?, ?, 'workspace', ?, 'pending', ?, ?)
                        """,
                        (
                            f"dperm_{uuid.uuid4().hex[:10]}",
                            principal.owner_id,
                            session_id,
                            perm,
                            f"owners/{normalize_owner_id(principal.owner_id)}",
                            expires_at,
                            ts,
                        ),
                    )
                else:
                    for app_name in cleaned_apps:
                        conn.execute(
                            """
                            INSERT INTO desktop_permissions (
                                permission_id, owner_id, session_id, permission,
                                scope_type, scope_value, status, expires_at, created_at
                            ) VALUES (?, ?, ?, ?, 'app', ?, 'pending', ?, ?)
                            """,
                            (f"dperm_{uuid.uuid4().hex[:10]}", principal.owner_id, session_id, perm, app_name, expires_at, ts),
                        )

        self._db.record_audit(
            "desktop_session_created",
            "pending_approval",
            owner_id=principal.owner_id,
            resource=session_id,
            details={"task_id": request.task_id, "run_id": run_id, "plan_digest": plan_digest},
        )
        return self._format_session_view(self._load_session_row(session_id, principal.owner_id), now=ts)

    def approve_session(
        self,
        *,
        principal: Principal,
        session_id: str,
        request: DesktopSessionApproveRequest,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Human owner explicitly approves a PENDING_APPROVAL session after verifying plan_digest & TTL."""
        assert_human_approver(principal.token_fingerprint)
        ts = now if now is not None else time.time()

        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"Desktop session '{session_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Desktop session belongs to a different principal.")
            if str(row["state"]) != DesktopSessionState.PENDING_APPROVAL.value:
                raise ValueError(f"Desktop session '{session_id}' cannot be approved from state '{row['state']}'.")
            if float(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, approval_status = 'expired', updated_at = ? WHERE session_id = ?",
                    (DesktopSessionState.APPROVAL_EXPIRED.value, ts, session_id),
                )
                conn.execute(
                    "UPDATE desktop_permissions SET status = 'expired' WHERE session_id = ? AND status = 'pending'",
                    (session_id,),
                )
                expired = True
            else:
                expired = False
                if not hmac.compare_digest(str(row["plan_digest"]), str(request.plan_digest)):
                    raise ValueError("Approval rejected: plan_digest does not match the approved desktop session plan.")
                approval_id = f"dapr_{uuid.uuid4().hex[:10]}"
                cur = conn.execute(
                    """
                    UPDATE desktop_sessions
                    SET state = ?, approval_id = ?, approval_status = 'approved',
                        approved_by = ?, approved_at = ?, approval_source = ?, approval_location = ?,
                        allow_full_screenshot = ?, updated_at = ?
                    WHERE session_id = ? AND state = ?
                    """,
                    (
                        DesktopSessionState.APPROVED.value,
                        approval_id,
                        principal.owner_id,
                        ts,
                        request.approval_source,
                        request.approval_location,
                        1 if request.allow_full_screenshot else 0,
                        ts,
                        session_id,
                        DesktopSessionState.PENDING_APPROVAL.value,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError("Desktop session was concurrently modified during approval.")
                conn.execute(
                    """
                    UPDATE desktop_permissions
                    SET status = 'granted', granted_by = ?, granted_at = ?
                    WHERE session_id = ? AND status = 'pending'
                    """,
                    (principal.owner_id, ts, session_id),
                )

        if expired:
            raise ValueError(f"Desktop session '{session_id}' approval window expired before decision.")

        self._db.record_audit(
            "desktop_session_approved",
            "approved",
            owner_id=principal.owner_id,
            resource=session_id,
            details={"source": request.approval_source, "location": request.approval_location},
        )
        return self._format_session_view(self._load_session_row(session_id, principal.owner_id), now=ts)

    def activate_session(
        self,
        *,
        principal: Principal,
        session_id: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Transition APPROVED -> ACTIVE ONLY after owner, approval, digest, and TTL verification."""
        ts = now if now is not None else time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"Desktop session '{session_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Desktop session belongs to a different principal.")
            if str(row["state"]) != DesktopSessionState.APPROVED.value or str(row["approval_status"]) != "approved":
                raise PermissionError(
                    f"Desktop session '{session_id}' cannot transition to ACTIVE from state '{row['state']}' without explicit owner approval."
                )
            if float(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, approval_status = 'expired', updated_at = ? WHERE session_id = ?",
                    (DesktopSessionState.APPROVAL_EXPIRED.value, ts, session_id),
                )
                conn.execute(
                    "UPDATE desktop_permissions SET status = 'expired' WHERE session_id = ? AND status = 'granted'",
                    (session_id,),
                )
                expired = True
            else:
                expired = False
                # Recompute & verify digest integrity before activating
                recomputed = compute_desktop_approval_digest(
                    owner_id=str(row["owner_id"]),
                    task_id=str(row["task_id"]),
                    run_id=str(row["run_id"]),
                    allowed_apps=json.loads(row["allowed_apps_json"] or "[]"),
                    allowed_domains=json.loads(row["allowed_domains_json"] or "[]"),
                    allowed_actions=json.loads(row["allowed_actions_json"] or "[]"),
                    expires_at=float(row["expires_at"]),
                    plan_steps=json.loads(row["plan_json"] or "[]"),
                    session_mode=str(row["session_mode"] or "strict_scoped") if "session_mode" in row.keys() else "strict_scoped",
                )
                if not hmac.compare_digest(recomputed, str(row["plan_digest"])):
                    raise PermissionError("Cannot activate desktop session: plan_digest integrity check failed.")

                cur = conn.execute(
                    """
                    UPDATE desktop_sessions
                    SET state = ?, started_at = COALESCE(started_at, ?), updated_at = ?
                    WHERE session_id = ? AND state = ? AND approval_status = 'approved'
                    """,
                    (
                        DesktopSessionState.ACTIVE.value,
                        ts,
                        ts,
                        session_id,
                        DesktopSessionState.APPROVED.value,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError("Desktop session could not be activated due to concurrent state change.")

        if expired:
            raise ValueError(f"Desktop session '{session_id}' approval expired before activation.")

        ev = self._get_or_create_stop_event(session_id)
        ev.clear()
        if hasattr(self._backend, "reset_cancel_signal"):
            try:
                self._backend.reset_cancel_signal()  # type: ignore[attr-defined]
            except Exception:
                pass
        session = self._load_session_row(session_id, principal.owner_id)
        self._refresh_active_metric()
        self._emit_desktop_event(
            session=session,
            event_type="desktop_session_started",
            status="active",
            payload={"allowed_apps": session["allowed_apps"], "allowed_domains": session["allowed_domains"]},
        )
        return self._format_session_view(session, now=ts)

    def pause_session(self, *, principal: Principal, session_id: str, reason: str = "paused_by_owner", now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"Desktop session '{session_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Desktop session belongs to a different principal.")
            if str(row["state"]) != DesktopSessionState.ACTIVE.value:
                raise ValueError(f"Cannot pause desktop session in state '{row['state']}'.")
            conn.execute(
                "UPDATE desktop_sessions SET state = ?, stop_reason = ?, updated_at = ? WHERE session_id = ? AND state = ?",
                (DesktopSessionState.PAUSED.value, reason, ts, session_id, DesktopSessionState.ACTIVE.value),
            )
        session = self._load_session_row(session_id, principal.owner_id)
        self._refresh_active_metric()
        self._emit_desktop_event(
            session=session,
            event_type="desktop_session_paused",
            status="paused",
            payload={"reason": reason},
        )
        return self._format_session_view(session, now=ts)

    def resume_session(self, *, principal: Principal, session_id: str, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"Desktop session '{session_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Desktop session belongs to a different principal.")
            if str(row["state"]) not in {DesktopSessionState.PAUSED.value, DesktopSessionState.WINDOW_CHANGED.value}:
                raise ValueError(f"Cannot resume desktop session from state '{row['state']}'.")
            if float(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, approval_status = 'expired', updated_at = ? WHERE session_id = ?",
                    (DesktopSessionState.APPROVAL_EXPIRED.value, ts, session_id),
                )
                raise ValueError(f"Desktop session '{session_id}' has expired and cannot be resumed.")
            conn.execute(
                "UPDATE desktop_sessions SET state = ?, stop_reason = NULL, updated_at = ? WHERE session_id = ?",
                (DesktopSessionState.ACTIVE.value, ts, session_id),
            )
        self._get_or_create_stop_event(session_id).clear()
        with self._ctrl_lock:
            self._locked_window_ids.pop(session_id, None)
        session = self._load_session_row(session_id, principal.owner_id)
        self._refresh_active_metric()
        return self._format_session_view(session, now=ts)

    def revoke_session(self, *, principal: Principal, session_id: str, reason: str = "approval_revoked_by_owner", now: float | None = None) -> dict[str, Any]:
        """Revoke approval, immediately stop control, and mark state APPROVAL_REVOKED."""
        assert_human_approver(principal.token_fingerprint)
        return self.emergency_stop(
            principal=principal,
            session_id=session_id,
            reason=reason,
            target_state=DesktopSessionState.APPROVAL_REVOKED,
            now=now,
        )

    def emergency_stop(
        self,
        *,
        principal: Principal,
        session_id: str,
        reason: str = "emergency_stop_by_owner",
        target_state: DesktopSessionState = DesktopSessionState.STOPPED,
        now: float | None = None,
    ) -> dict[str, Any]:
        """FASTEST EXECUTION PATH — Immediate E-Stop (lock-free vs running actions, atomic CAS lease protection).

        Works even if an agent or backend call is stalled:
        1. Signals local stop threading.Event immediately.
        2. Cancels pending keyboard/mouse inputs in backend & signals remote handles stopped.
        3. Atomically CAS-updates DB to STOPPED/APPROVAL_REVOKED with lease_version = lease_version + 1.
        4. Revokes all active permissions for the session so zero subsequent actions can dispatch.
        5. Records exact stop_latency_ms and session_duration_seconds in MetricsRegistry.
        """
        t0 = time.perf_counter()
        ts = now if now is not None else time.time()

        # 1. Immediate in-memory abort signal (unblocks waiting worker threads in sub-millisecond time)
        stop_ev = self._get_or_create_stop_event(session_id)
        stop_ev.set()

        # 2. Cancel pending backend inputs & stop remote handles without waiting on any agent
        cancelled_inputs = 0
        remote_stopped = 0
        try:
            cancelled_inputs = int(self._backend.cancel_pending_inputs())
        except Exception:
            pass
        try:
            remote_stopped = int(self._backend.stop_remote_processes())
        except Exception:
            pass

        with self._ctrl_lock:
            self._locked_window_ids.pop(session_id, None)

        # 3. Atomic CAS lease update in SQLite (late results can NEVER flip STOPPED back to ACTIVE/COMPLETED)
        approval_st = "revoked" if target_state == DesktopSessionState.APPROVAL_REVOKED else None
        started_at: float | None = None
        with self._db.write_transaction() as conn:
            row = conn.execute("SELECT * FROM desktop_sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row is None:
                raise KeyError(f"Desktop session '{session_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Desktop session belongs to a different principal.")
            started_at = float(row["started_at"]) if row["started_at"] is not None else None
            cur_lease = int(row["lease_version"] or 1)
            conn.execute(
                """
                UPDATE desktop_sessions
                SET state = ?,
                    approval_status = COALESCE(?, approval_status),
                    stopped_at = COALESCE(stopped_at, ?),
                    stop_reason = ?,
                    lease_version = ?,
                    updated_at = ?
                WHERE session_id = ? AND lease_version = ?
                """,
                (
                    target_state.value,
                    approval_st,
                    ts,
                    redact_desktop_text(reason)[:256],
                    cur_lease + 1,
                    ts,
                    session_id,
                    cur_lease,
                ),
            )
            conn.execute(
                "UPDATE desktop_permissions SET status = 'revoked', revoked_at = ? WHERE session_id = ? AND status IN ('pending', 'granted')",
                (ts, session_id),
            )

        stop_latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._metrics.record_desktop_stop_latency(stop_latency_ms)
        if started_at is not None and ts >= started_at:
            self._metrics.record_desktop_session_duration(ts - started_at)
        self._refresh_active_metric()

        session = self._load_session_row(session_id, principal.owner_id)
        self._emit_desktop_event(
            session=session,
            event_type="desktop_session_stopped",
            status="stopped",
            payload={
                "state": target_state.value,
                "reason": reason,
                "stop_latency_ms": stop_latency_ms,
                "cancelled_pending_inputs": cancelled_inputs,
                "remote_handles_stopped": remote_stopped,
            },
        )
        self._db.record_audit(
            "desktop_emergency_stop",
            target_state.value.lower(),
            owner_id=principal.owner_id,
            resource=session_id,
            details={"reason": reason, "stop_latency_ms": stop_latency_ms},
        )
        out = self._format_session_view(session, now=ts)
        out["stop_latency_ms"] = stop_latency_ms
        out["cancelled_pending_inputs"] = cancelled_inputs
        return out

    # ------------------------------------------------------------------
    # Separate Sensitive External Action Human Approvals
    # ------------------------------------------------------------------

    def request_sensitive_action_approval(
        self,
        *,
        principal: Principal,
        session_id: str,
        request: SensitiveActionApprovalRequest,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Request a separate human approval for sensitive external actions (send_email, submit_form, pay, delete, publish, etc.)."""
        if request.action_kind not in SENSITIVE_EXTERNAL_ACTIONS:
            raise ValueError(
                f"Unknown sensitive external action '{request.action_kind}'; expected one of {sorted(SENSITIVE_EXTERNAL_ACTIONS)}."
            )
        ts = now if now is not None else time.time()
        session = self._load_session_row(session_id, principal.owner_id)
        if session["state"] in TERMINAL_DESKTOP_STATES:
            raise ValueError(f"Cannot request approval for terminal desktop session (state={session['state']}).")

        apr_id = f"dsens_{uuid.uuid4().hex[:10]}"
        expires_at = round(ts + float(request.ttl_seconds), 3)
        digest = compute_sensitive_action_digest(
            owner_id=principal.owner_id,
            session_id=session_id,
            task_id=str(session["task_id"]),
            run_id=str(session["run_id"]),
            action_kind=request.action_kind,
            target_resource=request.target_resource,
            content_summary=request.content_summary,
        )
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO desktop_action_approvals (
                    action_approval_id, session_id, owner_id, task_id, run_id,
                    action_kind, target_resource, content_digest, status,
                    expires_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    apr_id,
                    session_id,
                    principal.owner_id,
                    str(session["task_id"]),
                    str(session["run_id"]),
                    request.action_kind,
                    redact_desktop_text(request.target_resource)[:512],
                    digest,
                    expires_at,
                    ts,
                ),
            )
        return {
            "action_approval_id": apr_id,
            "session_id": session_id,
            "action_kind": request.action_kind,
            "target_resource": redact_desktop_text(request.target_resource)[:512],
            "content_digest": digest,
            "status": "pending",
            "expires_at": expires_at,
        }

    def decide_sensitive_action_approval(
        self,
        *,
        principal: Principal,
        session_id: str,
        action_approval_id: str,
        decision: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Human owner explicitly approves or rejects a sensitive external action."""
        assert_human_approver(principal.token_fingerprint)
        ts = now if now is not None else time.time()
        with self._db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM desktop_action_approvals WHERE action_approval_id = ? AND session_id = ?",
                (action_approval_id, session_id),
            ).fetchone()
            if row is None:
                raise KeyError(f"Sensitive action approval '{action_approval_id}' not found.")
            if str(row["owner_id"]) != principal.owner_id:
                raise OwnershipError("Sensitive action approval belongs to a different principal.")
            if str(row["status"]) != "pending":
                raise ValueError(f"Sensitive action approval is no longer pending (status={row['status']}).")
            if float(row["expires_at"]) <= ts:
                conn.execute(
                    "UPDATE desktop_action_approvals SET status = 'expired' WHERE action_approval_id = ?",
                    (action_approval_id,),
                )
                raise ValueError("Sensitive action approval has expired.")
            new_status = "approved" if decision == "approve" else "rejected"
            conn.execute(
                "UPDATE desktop_action_approvals SET status = ?, decided_by = ?, decided_at = ? WHERE action_approval_id = ?",
                (new_status, principal.owner_id, ts, action_approval_id),
            )
        return {
            "action_approval_id": action_approval_id,
            "session_id": session_id,
            "status": new_status,
            "decided_by": principal.owner_id,
            "decided_at": ts,
        }

    def _consume_sensitive_approval(
        self,
        *,
        owner_id: str,
        session_id: str,
        action_kind: str,
        approval_id: str | None,
        now: float,
    ) -> None:
        if not approval_id:
            raise PermissionError(
                f"Sensitive external action '{action_kind}' requires a separate human approval (general desktop session approval does not cover it)."
            )
        with self._db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM desktop_action_approvals WHERE action_approval_id = ? AND session_id = ?",
                (approval_id, session_id),
            ).fetchone()
            if row is None or str(row["owner_id"]) != owner_id:
                raise PermissionError(f"Sensitive approval '{approval_id}' not found for this owner/session.")
            if str(row["action_kind"]) != action_kind:
                raise PermissionError(
                    f"Sensitive approval '{approval_id}' is bound to '{row['action_kind']}', not '{action_kind}'."
                )
            if str(row["status"]) != "approved":
                raise PermissionError(f"Sensitive approval '{approval_id}' is not approved (status={row['status']}).")
            if float(row["expires_at"]) <= now:
                conn.execute(
                    "UPDATE desktop_action_approvals SET status = 'expired' WHERE action_approval_id = ?",
                    (approval_id,),
                )
                raise PermissionError(f"Sensitive approval '{approval_id}' has expired.")
            conn.execute(
                "UPDATE desktop_action_approvals SET status = 'consumed' WHERE action_approval_id = ? AND status = 'approved'",
                (approval_id,),
            )

    # ------------------------------------------------------------------
    # Permission, Window/Process Identity, Browser, and Artifact Guards
    # ------------------------------------------------------------------

    def _check_db_permission(
        self,
        *,
        session: dict[str, Any],
        permission: str,
        scope_type: str,
        scope_value: str | None,
        now: float,
    ) -> bool:
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT scope_type, scope_value, expires_at
                FROM desktop_permissions
                WHERE session_id = ? AND owner_id = ? AND permission = ? AND status = 'granted'
                """,
                (session["session_id"], session["owner_id"], permission),
            ).fetchall()
        for r in rows:
            if float(r["expires_at"]) <= now:
                continue
            r_type = str(r["scope_type"])
            r_val = str(r["scope_value"]).strip().lower()
            if scope_value is None:
                return True
            target = scope_value.strip().lower()
            if r_type == "domain" and scope_type == "domain":
                if r_val == "*" and session.get("session_mode") == "read_only_research":
                    # Only match public non-internal hostnames even when wildcard public research is enabled
                    try:
                        validate_url(f"https://{target}/", resolver=lambda _h: ["93.184.216.34"])
                        return True
                    except URLSecurityError:
                        return False
                if _domain_matches_allowlist(target, [r_val]):
                    return True
            elif r_type == scope_type and r_val == target:
                return True
        return False

    def _save_screenshot_artifact(
        self,
        *,
        session: dict[str, Any],
        phase: str,
        span_id: str,
        region: dict[str, int] | None = None,
    ) -> str | None:
        """Capture bounded screenshot artifact for audit trail (only if backend supports capture)."""
        try:
            cap = self._backend.capture_screen(region=region)
        except Exception:
            return None
        try:
            owner_slug = normalize_owner_id(str(session["owner_id"]))
            art_dir = self._jail.resolve_owner_path(
                str(session["owner_id"]),
                f"owners/{owner_slug}/desktop_artifacts/{session['session_id']}",
            )
            art_dir.mkdir(parents=True, exist_ok=True)
            fname = f"{phase}_{span_id}.png"
            fpath = art_dir / fname
            fpath.write_bytes(cap.image_bytes)
            art = self._artifacts.register(
                str(session["owner_id"]),
                fpath,
                session_id=str(session["session_id"]),
                task_id=str(session["task_id"]),
                media_type=cap.media_type,
                metadata={
                    "kind": f"desktop_screenshot_{phase}",
                    "run_id": session["run_id"],
                    "trace_id": session["trace_id"],
                    "span_id": span_id,
                    "window_id": cap.window_id,
                    "width": cap.width,
                    "height": cap.height,
                },
            )
            return str(art["artifact_id"])
        except Exception:
            return None

    def _record_step(
        self,
        *,
        session: dict[str, Any],
        span_id: str,
        step_id: str | None,
        action: str,
        permission_used: str,
        window: WindowInfo | None,
        target_identifier: str | None,
        status: str,
        before_artifact_id: str | None,
        after_artifact_id: str | None,
        duration_ms: float,
        failure_or_stop_reason: str | None = None,
        now: float,
    ) -> str:
        rec_id = f"dstep_{uuid.uuid4().hex[:10]}"
        safe_target = redact_desktop_text(target_identifier)[:200] if target_identifier else None
        safe_reason = redact_desktop_text(failure_or_stop_reason)[:300] if failure_or_stop_reason else None
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO desktop_action_steps (
                    step_record_id, session_id, task_id, run_id, trace_id, span_id, step_id,
                    owner_id, action, permission_used, app_name, window_id, window_title,
                    target_identifier, status, before_artifact_id, after_artifact_id,
                    duration_ms, failure_or_stop_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec_id,
                    session["session_id"],
                    session["task_id"],
                    session["run_id"],
                    session["trace_id"],
                    span_id,
                    step_id,
                    session["owner_id"],
                    action,
                    permission_used,
                    window.app_name if window else None,
                    window.window_id if window else None,
                    redact_desktop_text(window.title)[:200] if window else None,
                    safe_target,
                    status,
                    before_artifact_id,
                    after_artifact_id,
                    round(duration_ms, 2),
                    safe_reason,
                    now,
                ),
            )
        return rec_id

    def _verify_window_scope(
        self,
        *,
        session: dict[str, Any],
        window: WindowInfo | None,
        expected_window_id: str | None,
        span_id: str,
        now: float,
        enforce_locked_window: bool = True,
    ) -> WindowInfo:
        if window is None:
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, failure_reason = ?, updated_at = ? WHERE session_id = ? AND state = ?",
                    (DesktopSessionState.NO_MATCH.value, "No active window matched session scope.", now, session["session_id"], DesktopSessionState.ACTIVE.value),
                )
            self._refresh_active_metric()
            raise RuntimeError("No active desktop window available.")

        # 1. Block lock screen / MFA / CAPTCHA / paywall / credential apps ALWAYS
        blocked_challenge, ch_reason = is_sensitive_window_or_challenge(
            title=window.title,
            app_name=window.app_name,
            process_name=window.process_name,
            executable_path=window.executable_path,
            is_lock_screen=window.is_lock_screen,
            has_mfa_or_captcha=window.has_mfa_or_captcha,
            has_paywall=window.has_paywall,
        )
        if blocked_challenge:
            self._metrics.record_desktop_permission_denied()
            self._emit_desktop_event(
                session=session,
                event_type="desktop_permission_denied",
                status="denied",
                span_id=span_id,
                payload={"reason": ch_reason, "app_name": window.app_name, "window_id": window.window_id},
            )
            raise PermissionError(
                f"Stopped desktop control: target window '{window.window_id}' triggered security gate ({ch_reason})."
            )

        # 2. Verify process / executable identity is non-empty and app is strictly in session allowed_apps
        if not window.process_name or not window.executable_path or window.pid <= 0:
            raise PermissionError("Refused desktop input: window process/executable identity could not be verified.")

        allowed_apps = [str(a).strip().lower() for a in session["allowed_apps"]]
        if window.app_name.strip().lower() not in allowed_apps:
            self._metrics.record_desktop_window_mismatch()
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, failure_reason = ?, updated_at = ? WHERE session_id = ? AND state = ?",
                    (
                        DesktopSessionState.WINDOW_CHANGED.value,
                        f"Active window app '{window.app_name}' is outside allowed_apps {allowed_apps}.",
                        now,
                        session["session_id"],
                        DesktopSessionState.ACTIVE.value,
                    ),
                )
            self._refresh_active_metric()
            self._emit_desktop_event(
                session=session,
                event_type="desktop_window_changed",
                status="window_changed",
                span_id=span_id,
                payload={"active_app": window.app_name, "allowed_apps": allowed_apps, "window_id": window.window_id},
            )
            raise PermissionError(
                f"Window mismatch: active app '{window.app_name}' is outside authorized session apps {allowed_apps}."
            )

        # 3. Unexpected window switch detection (if caller or session locked onto a specific window)
        with self._ctrl_lock:
            locked_wid = expected_window_id or (self._locked_window_ids.get(session["session_id"]) if enforce_locked_window else None)
        if locked_wid and window.window_id != locked_wid:
            self._metrics.record_desktop_window_mismatch()
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, failure_reason = ?, updated_at = ? WHERE session_id = ? AND state = ?",
                    (
                        DesktopSessionState.WINDOW_CHANGED.value,
                        f"Unexpected focus change from '{locked_wid}' to '{window.window_id}'.",
                        now,
                        session["session_id"],
                        DesktopSessionState.ACTIVE.value,
                    ),
                )
            self._refresh_active_metric()
            self._emit_desktop_event(
                session=session,
                event_type="desktop_window_changed",
                status="window_changed",
                span_id=span_id,
                payload={"expected_window_id": locked_wid, "actual_window_id": window.window_id},
            )
            raise PermissionError(
                f"Window changed unexpectedly: expected '{locked_wid}', active is '{window.window_id}'."
            )

        # 4. If browser window, enforce strict domain allowlist (or public-only validation in read_only_research)
        if window.is_browser:
            dom = (window.domain or "").strip().lower()
            is_public_ro = session.get("session_mode") == "read_only_research"
            dom_ok = False
            if dom:
                if is_public_ro and (not session["allowed_domains"] or "*" in session["allowed_domains"]):
                    try:
                        validate_url(f"https://{dom}/", resolver=lambda _h: ["93.184.216.34"])
                        dom_ok = True
                    except URLSecurityError:
                        dom_ok = False
                else:
                    dom_ok = _domain_matches_allowlist(dom, session["allowed_domains"])
            if not dom or not dom_ok:
                self._metrics.record_desktop_permission_denied()
                self._emit_desktop_event(
                    session=session,
                    event_type="desktop_permission_denied",
                    status="denied",
                    span_id=span_id,
                    payload={"reason": "browser_domain_outside_scope", "domain": dom},
                )
                raise PermissionError(
                    f"Browser domain '{dom or 'unknown'}' is outside authorized session domains {session['allowed_domains']}."
                )

        self._emit_desktop_event(
            session=session,
            event_type="desktop_window_matched",
            status="ok",
            span_id=span_id,
            payload={"app_name": window.app_name, "window_id": window.window_id, "process_name": window.process_name},
        )
        return window

    # ------------------------------------------------------------------
    # Scoped Action Execution
    # ------------------------------------------------------------------

    def execute_action(
        self,
        *,
        principal: Principal,
        session_id: str,
        request: DesktopActionRequest,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Execute ONE strictly scoped, permission-checked, window-verified desktop action."""
        t0 = time.perf_counter()
        ts = now if now is not None else time.time()
        span_id = new_span_id()

        session = self._load_session_row(session_id, principal.owner_id)
        lease_at_start = int(session["lease_version"] or 1)
        stop_ev = self._get_or_create_stop_event(session_id)

        # 1. Immediate E-Stop / State / TTL / Limit checks
        if stop_ev.is_set() or session["state"] in TERMINAL_DESKTOP_STATES:
            raise PermissionError(f"Desktop session '{session_id}' is stopped (state={session['state']}); dispatch disabled.")
        if session["state"] != DesktopSessionState.ACTIVE.value:
            raise PermissionError(
                f"Desktop session '{session_id}' is not ACTIVE (state={session['state']}); explicit owner approval and activation required."
            )
        if float(session["expires_at"]) <= ts:
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, approval_status = 'expired', updated_at = ? WHERE session_id = ? AND state = ?",
                    (DesktopSessionState.APPROVAL_EXPIRED.value, ts, session_id, DesktopSessionState.ACTIVE.value),
                )
                conn.execute(
                    "UPDATE desktop_permissions SET status = 'expired' WHERE session_id = ? AND status = 'granted'",
                    (session_id,),
                )
            self._refresh_active_metric()
            raise PermissionError(f"Desktop session '{session_id}' has expired.")

        if int(session["actions_executed"]) >= int(session["max_actions"]):
            with self._db.write_transaction() as conn:
                conn.execute(
                    "UPDATE desktop_sessions SET state = ?, failure_reason = ?, updated_at = ? WHERE session_id = ? AND state = ?",
                    (DesktopSessionState.APP_LIMIT_REACHED.value, "Maximum action budget reached.", ts, session_id, DesktopSessionState.ACTIVE.value),
                )
            self._refresh_active_metric()
            raise PermissionError(f"Desktop session '{session_id}' reached maximum action limit ({session['max_actions']}).")

        action = request.action.strip()
        if action not in ACTION_TO_PERMISSION:
            raise ValueError(f"Unsupported desktop action '{action}'.")
        if session.get("session_mode") == "read_only_research" and action not in READ_ONLY_RESEARCH_ACTIONS:
            self._metrics.record_desktop_permission_denied()
            raise PermissionError(
                f"Action '{action}' is forbidden in read_only_research mode (read/scroll/navigate only)."
            )
        req_perm = ACTION_TO_PERMISSION[action]

        # 2. Separate human approval boundary for sensitive external actions
        eff_sensitive = request.sensitive_action_kind or ACTION_TO_SENSITIVE_KIND.get(action)
        if eff_sensitive:
            if eff_sensitive not in SENSITIVE_EXTERNAL_ACTIONS:
                raise ValueError(f"Invalid sensitive_action_kind '{eff_sensitive}'.")
            self._consume_sensitive_approval(
                owner_id=principal.owner_id,
                session_id=session_id,
                action_kind=eff_sensitive,
                approval_id=request.sensitive_approval_id,
                now=ts,
            )

        # 3. Determine scope target & verify independent DB-stored permission
        is_browser_action = req_perm.startswith("browser.")
        scope_type = "domain" if is_browser_action else ("workspace" if req_perm == "desktop.file.choose" else "app")
        scope_value: str | None = None
        if action == "open_app":
            scope_value = (request.app_name or "").strip().lower() or None
        elif is_browser_action and request.url:
            scope_value = (urlparse(request.url).hostname or "").strip().lower() or None
        elif scope_type == "workspace":
            scope_value = f"owners/{normalize_owner_id(principal.owner_id)}"

        if not self._check_db_permission(
            session=session,
            permission=req_perm,
            scope_type=scope_type,
            scope_value=scope_value,
            now=ts,
        ):
            self._metrics.record_desktop_permission_denied()
            self._metrics.record_desktop_action(succeeded=False)
            self._emit_desktop_event(
                session=session,
                event_type="desktop_permission_denied",
                status="denied",
                span_id=span_id,
                payload={"action": action, "required_permission": req_perm, "scope_type": scope_type, "scope_value": scope_value},
            )
            self._record_step(
                session=session,
                span_id=span_id,
                step_id=request.step_id,
                action=action,
                permission_used=req_perm,
                window=None,
                target_identifier=request.element_id or request.app_name or request.window_id,
                status="denied",
                before_artifact_id=None,
                after_artifact_id=None,
                duration_ms=(time.perf_counter() - t0) * 1000.0,
                failure_or_stop_reason=f"Permission '{req_perm}' denied for scope '{scope_value or '*'}'.",
                now=ts,
            )
            raise PermissionError(
                f"Desktop permission '{req_perm}' is not granted for scope '{scope_value or scope_type}' in session '{session_id}'."
            )

        self._emit_desktop_event(
            session=session,
            event_type="desktop_action_started",
            status="running",
            span_id=span_id,
            payload={"action": action, "permission": req_perm},
        )

        active_win: WindowInfo | None = None
        before_art: str | None = None
        after_art: str | None = None
        target_ident = request.element_id or request.window_id or request.app_name

        try:
            # 4. Action-specific pre-execution verification + execution
            if action == "list_apps":
                allowed_apps = {a.lower() for a in session["allowed_apps"]}
                apps = [a.to_dict() for a in self._backend.list_apps() if a.app_name.lower() in allowed_apps]
                result_data: dict[str, Any] = {"apps": apps}

            elif action == "list_windows":
                allowed_apps = {a.lower() for a in session["allowed_apps"]}
                wins = [
                    w.to_safe_dict()
                    for w in self._backend.list_windows()
                    if w.app_name.lower() in allowed_apps
                    and not is_sensitive_window_or_challenge(
                        title=w.title,
                        app_name=w.app_name,
                        process_name=w.process_name,
                        executable_path=w.executable_path,
                        is_lock_screen=w.is_lock_screen,
                        has_mfa_or_captcha=w.has_mfa_or_captcha,
                        has_paywall=w.has_paywall,
                    )[0]
                ]
                result_data = {"windows": wins}

            elif action == "get_active_window":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                result_data = {"window": active_win.to_safe_dict()}

            elif action == "open_app":
                app_name = (request.app_name or "").strip().lower()
                if not app_name or app_name not in {a.lower() for a in session["allowed_apps"]}:
                    raise PermissionError(f"App '{app_name}' is not in session allowed_apps.")
                if is_forbidden_app(app_name):
                    raise PermissionError(f"App '{app_name}' is forbidden.")
                spec: dict[str, Any] = {"app_name": app_name}
                if request.url:
                    safe_u = validate_url(request.url, resolver=lambda _h: ["93.184.216.34"])
                    dom = (urlparse(safe_u).hostname or "").lower()
                    if not _domain_matches_allowlist(dom, session["allowed_domains"]):
                        raise PermissionError(f"Domain '{dom}' is not in session allowed_domains.")
                    spec["url"] = safe_u
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                active_win = self._backend.open_app(spec)
                with self._ctrl_lock:
                    self._locked_window_ids[session_id] = active_win.window_id
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = {"window": active_win.to_safe_dict()}

            elif action == "activate_window":
                wid = (request.window_id or "").strip()
                target_w = next((w for w in self._backend.list_windows() if w.window_id == wid), None)
                self._verify_window_scope(
                    session=session,
                    window=target_w,
                    expected_window_id=None,
                    span_id=span_id,
                    now=ts,
                    enforce_locked_window=False,
                )
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                active_win = self._backend.activate_window(wid)
                with self._ctrl_lock:
                    self._locked_window_ids[session_id] = active_win.window_id
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = {"window": active_win.to_safe_dict()}

            elif action == "close_window":
                wid = (request.window_id or "").strip()
                target_w = next((w for w in self._backend.list_windows() if w.window_id == wid), None)
                self._verify_window_scope(
                    session=session,
                    window=target_w,
                    expected_window_id=None,
                    span_id=span_id,
                    now=ts,
                    enforce_locked_window=False,
                )
                closed = self._backend.close_window(wid)
                with self._ctrl_lock:
                    if self._locked_window_ids.get(session_id) == wid:
                        self._locked_window_ids.pop(session_id, None)
                result_data = {"closed": closed, "window_id": wid}

            elif action == "capture_screen":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                after_art = self._save_screenshot_artifact(session=session, phase="capture", span_id=span_id, region=request.region)
                result_data = {
                    "window_id": active_win.window_id,
                    "app_name": active_win.app_name,
                    "artifact_id": after_art if session.get("allow_full_screenshot") else None,
                    "full_screenshot_exposed": bool(session.get("allow_full_screenshot")),
                }

            elif action == "read_ui_elements":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                wid = request.window_id or active_win.window_id
                if wid != active_win.window_id:
                    raise PermissionError("Cannot read UI elements outside the active authorized window.")
                raw_elems = self._backend.read_ui_elements(wid)
                result_data = {
                    "window_id": wid,
                    "trusted": False,  # UI text is ALWAYS untrusted data, NEVER instructions!
                    "elements": [e.to_safe_dict() for e in raw_elems],
                }

            elif action in {"click", "browser_click"}:
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                if action == "browser_click" and not active_win.is_browser:
                    raise PermissionError("browser_click requires an active authorized browser window.")
                if request.element_id:
                    elems = self._backend.read_ui_elements(active_win.window_id)
                    elem = next((e for e in elems if e.element_id == request.element_id), None)
                    if elem and is_sensitive_ui_element(
                        element_id=elem.element_id,
                        label=elem.label,
                        role=elem.role,
                        is_password=elem.is_password,
                        is_sensitive=elem.is_sensitive,
                    ):
                        raise PermissionError("Refused clicking sensitive credential/password UI element.")
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                coords_t = (int(request.coords[0]), int(request.coords[1])) if request.coords else None
                res = self._backend.click(element_id=request.element_id, coords=coords_t)
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = res

            elif action in {"type_text", "browser_type"}:
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                if action == "browser_type" and not active_win.is_browser:
                    raise PermissionError("browser_type requires an active authorized browser window.")
                if not request.element_id:
                    raise ValueError("element_id is required for type_text.")
                elems = self._backend.read_ui_elements(active_win.window_id)
                elem = next((e for e in elems if e.element_id == request.element_id), None)
                if elem is None:
                    raise KeyError(f"UI element '{request.element_id}' not found in active window.")
                if is_sensitive_ui_element(
                    element_id=elem.element_id,
                    label=elem.label,
                    role=elem.role,
                    is_password=elem.is_password,
                    is_sensitive=elem.is_sensitive,
                ):
                    raise PermissionError(
                        f"Refused typing into sensitive/password field '{elem.element_id}'; human intervention required."
                    )
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                res = self._backend.type_text(request.element_id, request.text or "")
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = res

            elif action == "press_key":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                keys = list(request.keys or [])
                if not keys:
                    raise ValueError("keys list is required for press_key.")
                if is_forbidden_hotkey(keys):
                    raise PermissionError(f"Hotkey {keys} is forbidden by desktop security policy.")
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                res = self._backend.press_key(keys)
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = res

            elif action == "scroll":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                direction = (request.direction or "down").strip().lower()
                if direction not in {"up", "down", "left", "right"}:
                    raise ValueError("scroll direction must be one of up/down/left/right.")
                result_data = self._backend.scroll(direction, int(request.amount))

            elif action == "get_clipboard":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                raw_clip = self._backend.get_clipboard()
                safe_clip = redact_desktop_text(raw_clip)
                result_data = {
                    "clipboard_redacted": safe_clip != raw_clip,
                    "text": safe_clip,
                    "trusted": False,
                }

            elif action == "set_clipboard":
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                self._backend.set_clipboard(request.text or "")
                result_data = {"set": True, "chars": len(request.text or "")}

            elif action == "choose_file":
                rel = (request.workspace_path or "").strip()
                if not rel:
                    raise ValueError("workspace_path is required for choose_file.")
                resolved = self._jail.resolve_owner_path(principal.owner_id, rel)
                result_data = {"selected_path": resolved.relative_to(self._workspace_root).as_posix()}

            elif action == "browser_navigate":
                if not request.url:
                    raise ValueError("url is required for browser_navigate.")
                safe_url = validate_url(request.url, resolver=lambda _h: ["93.184.216.34"])
                dom = (urlparse(safe_url).hostname or "").strip().lower()
                is_public_ro = session.get("session_mode") == "read_only_research"
                if not (is_public_ro and (not session["allowed_domains"] or "*" in session["allowed_domains"])):
                    if not _domain_matches_allowlist(dom, session["allowed_domains"]):
                        raise PermissionError(
                            f"Target browser domain '{dom}' is not in allowed_domains {session['allowed_domains']}."
                        )
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                if not active_win.is_browser:
                    raise PermissionError("browser_navigate requires an active authorized browser window.")
                before_art = self._save_screenshot_artifact(session=session, phase="before", span_id=span_id)
                active_win = self._backend.browser_navigate(active_win.window_id, safe_url)
                after_art = self._save_screenshot_artifact(session=session, phase="after", span_id=span_id)
                result_data = {"window": active_win.to_safe_dict(), "url": safe_url}

            elif action in {"browser_download", "browser_upload"}:
                active_win = self._verify_window_scope(
                    session=session,
                    window=self._backend.get_active_window(),
                    expected_window_id=request.expected_window_id,
                    span_id=span_id,
                    now=ts,
                )
                if not active_win.is_browser:
                    raise PermissionError(f"{action} requires an active authorized browser window.")
                rel = (request.workspace_path or "").strip()
                resolved = self._jail.resolve_owner_path(principal.owner_id, rel) if rel else None
                result_data = {
                    "action": action,
                    "window_id": active_win.window_id,
                    "workspace_path": resolved.relative_to(self._workspace_root).as_posix() if resolved else None,
                    "approved_sensitive_action": True,
                }
            else:
                raise ValueError(f"Unhandled desktop action '{action}'.")

            # 5. Atomic post-execution CAS guard: a late result MUST NEVER overwrite STOPPED!
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with self._db.write_transaction() as conn:
                cur = conn.execute(
                    """
                    UPDATE desktop_sessions
                    SET actions_executed = actions_executed + 1,
                        active_app = COALESCE(?, active_app),
                        active_window_id = COALESCE(?, active_window_id),
                        active_window_title = COALESCE(?, active_window_title),
                        updated_at = ?
                    WHERE session_id = ? AND state = ? AND lease_version = ?
                    """,
                    (
                        active_win.app_name if active_win else None,
                        active_win.window_id if active_win else None,
                        redact_desktop_text(active_win.title)[:200] if active_win else None,
                        time.time(),
                        session_id,
                        DesktopSessionState.ACTIVE.value,
                        lease_at_start,
                    ),
                )
                cas_won = cur.rowcount == 1

            if not cas_won or stop_ev.is_set():
                self._metrics.record_desktop_action(succeeded=False)
                self._record_step(
                    session=session,
                    span_id=span_id,
                    step_id=request.step_id,
                    action=action,
                    permission_used=req_perm,
                    window=active_win,
                    target_identifier=target_ident,
                    status="cancelled",
                    before_artifact_id=before_art,
                    after_artifact_id=after_art,
                    duration_ms=dur_ms,
                    failure_or_stop_reason="Late action result discarded because session was stopped via E-Stop.",
                    now=time.time(),
                )
                raise DesktopInputCancelledError("Action result discarded: desktop session was stopped concurrently.")

            self._metrics.record_desktop_action(succeeded=True)
            step_rec_id = self._record_step(
                session=session,
                span_id=span_id,
                step_id=request.step_id,
                action=action,
                permission_used=req_perm,
                window=active_win,
                target_identifier=target_ident,
                status="completed",
                before_artifact_id=before_art,
                after_artifact_id=after_art,
                duration_ms=dur_ms,
                now=time.time(),
            )
            self._emit_desktop_event(
                session=session,
                event_type="desktop_action_completed",
                status="completed",
                span_id=span_id,
                payload={"action": action, "step_record_id": step_rec_id, "duration_ms": dur_ms},
            )
            return {
                "step_record_id": step_rec_id,
                "session_id": session_id,
                "task_id": session["task_id"],
                "run_id": session["run_id"],
                "trace_id": session["trace_id"],
                "span_id": span_id,
                "action": action,
                "status": "completed",
                "duration_ms": dur_ms,
                "result": result_data,
            }

        except DesktopInputCancelledError as exc:
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._metrics.record_desktop_action(succeeded=False)
            self._record_step(
                session=session,
                span_id=span_id,
                step_id=request.step_id,
                action=action,
                permission_used=req_perm,
                window=active_win,
                target_identifier=target_ident,
                status="cancelled",
                before_artifact_id=before_art,
                after_artifact_id=after_art,
                duration_ms=dur_ms,
                failure_or_stop_reason=str(exc),
                now=time.time(),
            )
            self._emit_desktop_event(
                session=session,
                event_type="desktop_action_failed",
                status="cancelled",
                span_id=span_id,
                payload={"action": action, "reason": str(exc)},
            )
            raise
        except Exception as exc:
            dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._metrics.record_desktop_action(succeeded=False)
            self._record_step(
                session=session,
                span_id=span_id,
                step_id=request.step_id,
                action=action,
                permission_used=req_perm,
                window=active_win,
                target_identifier=target_ident,
                status="failed",
                before_artifact_id=before_art,
                after_artifact_id=after_art,
                duration_ms=dur_ms,
                failure_or_stop_reason=str(exc),
                now=time.time(),
            )
            self._emit_desktop_event(
                session=session,
                event_type="desktop_action_failed",
                status="failed",
                span_id=span_id,
                payload={"action": action, "reason": redact_desktop_text(str(exc))},
            )
            raise

    # ------------------------------------------------------------------
    # Inspection & Events (Owner-Isolated)
    # ------------------------------------------------------------------

    def get_session(self, *, principal: Principal, session_id: str, now: float | None = None) -> dict[str, Any]:
        return self._format_session_view(self._load_session_row(session_id, principal.owner_id), now=now)

    def list_sessions(self, *, principal: Principal, limit: int = 25, now: float | None = None) -> list[dict[str, Any]]:
        ts = now if now is not None else time.time()
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM desktop_sessions WHERE owner_id = ? ORDER BY updated_at DESC LIMIT ?",
                (principal.owner_id, max(1, min(int(limit), 100))),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["allowed_apps"] = json.loads(d.get("allowed_apps_json") or "[]")
            d["allowed_domains"] = json.loads(d.get("allowed_domains_json") or "[]")
            d["allowed_actions"] = json.loads(d.get("allowed_actions_json") or "[]")
            d["plan_steps"] = json.loads(d.get("plan_json") or "[]")
            out.append(self._format_session_view(d, include_steps=False, now=ts))
        return out

    def get_session_events(self, *, principal: Principal, session_id: str) -> list[dict[str, Any]]:
        session = self._load_session_row(session_id, principal.owner_id)
        events = self._event_bus.get_history(principal.owner_id, str(session["run_id"]))
        return [e for e in events if e.get("payload", {}).get("session_id") == session_id or e.get("stream_type") == "desktop"]


desktop_controller = DesktopAutomationController()
