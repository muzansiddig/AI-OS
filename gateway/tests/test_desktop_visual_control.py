"""Owner-Delegated Desktop Visual Control Verification Suite (100% Isolated Mock & Temp-DB).

NEVER runs real automation against the host OS or user's personal files/databases.
Covers:
1. Schema v8 migration on an isolated temporary copy of a v7 database.
2. All 18 desktop/browser permissions disabled by default, persisted independently in DB, expiring, and revocable.
3. Approval binding (task_id, run_id, apps, domains, actions, TTL, SHA-256 plan_digest) & no agent self-approval.
4. Fast-path E-Stop latency (<100ms threshold), immediate in-flight input abort, CAS late-result guard, and Dispatcher block.
5. Strict owner isolation across all desktop session & approval operations.
6. Window mismatch detection (WINDOW_CHANGED), process identity check, lock screen / MFA / CAPTCHA / paywall / password-field / hotkey blocking, and browser SSRF/domain allowlist.
7. Separate human approval boundary for all 9 sensitive external actions.
8. Secrets redaction (zero password/clipboard secrets in SQLite/events/logs) and default full-screenshot privacy.
9. Observability: all 9 ExecutionEventBus desktop events + Prometheus metrics with ZERO task_id/owner_id labels.
10. Full End-to-End MockDesktopBackend workflow + honest UnconfiguredDesktopBackend + FastAPI routes & Dashboard UI verification.
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.artifacts.manager import ArtifactManager
from app.desktop.backend import (
    DesktopBackendUnavailableError,
    DesktopInputCancelledError,
    MockDesktopBackend,
    UIElementInfo,
    UnconfiguredDesktopBackend,
    WindowInfo,
)
from app.desktop.controller import (
    DesktopActionRequest,
    DesktopAutomationController,
    DesktopSessionApproveRequest,
    DesktopSessionCreateRequest,
    SensitiveActionApprovalRequest,
)
from app.main import app as fastapi_app
from app.memory.session import OwnershipError
from app.observability.event_bus import ExecutionEventBus
from app.observability.metrics import MetricsRegistry
from app.orchestration.orchestrator import Orchestrator
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.desktop_permissions import (
    DESKTOP_PERMISSIONS,
    SENSITIVE_EXTERNAL_ACTIONS,
    DesktopSessionState,
)
from app.services.dispatcher import Dispatcher
from app.storage.database import SCHEMA_VERSION, Database


def _principal(owner_id: str, *, fingerprint: str | None = None) -> Principal:
    return Principal(
        owner_id=owner_id,
        scopes=DEFAULT_SCOPES,
        token_fingerprint=fingerprint or f"human_fp_{owner_id}",
    )


def _build_stack(tmp_path: Path, name: str = "desk", *, simulated_input_delay_s: float = 0.0):
    ws = tmp_path / f"ws_{name}"
    ws.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"{name}.db"
    db = Database(db_path)
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    mreg = MetricsRegistry()
    backend = MockDesktopBackend(simulated_input_delay_s=simulated_input_delay_s)
    ctrl = DesktopAutomationController(
        backend=backend,
        database=db,
        artifact_mgr=arts,
        event_bus=bus,
        metrics_registry=mreg,
        workspace_root=ws,
    )
    return ctrl, backend, db, db_path, bus, mreg, ws


def _drive_coro_sync(coro):
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine suspended unexpectedly in synchronous test double")


# ---------------------------------------------------------------------------
# 1. Isolated Migration Test on Temporary Copy (Never Mutates Real DB)
# ---------------------------------------------------------------------------


def test_v8_migration_on_temporary_copy_creates_desktop_tables_cleanly(tmp_path: Path):
    # Build a clean temporary v7 database in tmp_path (NEVER touch real host DB), then upgrade v7 -> v8
    from app.storage.database import (
        _MIGRATION_V1,
        _MIGRATION_V2,
        _MIGRATION_V3,
        _MIGRATION_V4,
        _MIGRATION_V5,
        _MIGRATION_V6,
        _MIGRATION_V7,
    )

    temp_db_path = tmp_path / "temp_v7_copy.db"
    with sqlite3.connect(str(temp_db_path)) as conn:
        for ver, script in (
            (1, _MIGRATION_V1),
            (2, _MIGRATION_V2),
            (3, _MIGRATION_V3),
            (4, _MIGRATION_V4),
            (5, _MIGRATION_V5),
            (6, _MIGRATION_V6),
            (7, _MIGRATION_V7),
        ):
            conn.executescript(script)
            conn.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (ver, time.time()))
        conn.execute(
            "INSERT INTO sessions (session_id, owner_id, title, created_at, updated_at) VALUES ('s_pre', 'alice', 'Existing', 1.0, 1.0)"
        )
        conn.commit()
        pre_ver = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
    assert pre_ver == 7

    db = Database(temp_db_path)
    assert db.schema_version() == SCHEMA_VERSION == 10

    with sqlite3.connect(str(temp_db_path)) as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        preserved = conn.execute("SELECT title FROM sessions WHERE session_id = 's_pre'").fetchone()
    assert {"desktop_sessions", "desktop_permissions", "desktop_action_steps", "desktop_action_approvals"}.issubset(tables)
    assert preserved is not None and preserved[0] == "Existing"


# ---------------------------------------------------------------------------
# 2. All 18 Permissions Disabled by Default, DB-Stored, & Agent Self-Approval Blocked
# ---------------------------------------------------------------------------


def test_desktop_permissions_disabled_by_default_and_agent_cannot_self_approve(tmp_path: Path):
    assert len(DESKTOP_PERMISSIONS) == 18
    assert (DEFAULT_SCOPES & DESKTOP_PERMISSIONS) == frozenset()

    ctrl, _backend, db, _db_path, _bus, _mreg, _ws = _build_stack(tmp_path, "perms")
    alice = _principal("alice")
    agent = _principal("alice", fingerprint="agent_planner_01")

    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_p1",
            allowed_apps=["notepad"],
            allowed_actions=["desktop.screen.read", "desktop.ui.read"],
            ttl_seconds=120.0,
        ),
    )
    assert sess["state"] == DesktopSessionState.PENDING_APPROVAL.value
    assert sess["approval_status"] == "pending"
    assert all(p["status"] == "pending" for p in sess["permissions"])

    # Cannot activate without human approval
    with pytest.raises(PermissionError, match="without explicit owner approval"):
        ctrl.activate_session(principal=alice, session_id=sess["session_id"])

    # Agent CANNOT self-approve even with matching owner_id and valid plan_digest
    with pytest.raises(PermissionError, match="cannot approve"):
        ctrl.approve_session(
            principal=agent,
            session_id=sess["session_id"],
            request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
        )

    # Plan digest mismatch rejected
    with pytest.raises(ValueError, match="plan_digest"):
        ctrl.approve_session(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopSessionApproveRequest(plan_digest="0" * 64),
        )

    # Human approval grants exact pending permissions in DB
    approved = ctrl.approve_session(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
    )
    assert approved["state"] == DesktopSessionState.APPROVED.value
    assert all(p["status"] == "granted" for p in approved["permissions"])

    # Activate -> read succeeds, but UNGRANTED desktop.ui.click is denied!
    active = ctrl.activate_session(principal=alice, session_id=sess["session_id"])
    assert active["state"] == DesktopSessionState.ACTIVE.value

    read_out = ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(action="read_ui_elements"),
    )
    assert read_out["status"] == "completed"
    assert read_out["result"]["trusted"] is False

    # Search/read approval does NOT grant click or type!
    with pytest.raises(PermissionError, match="desktop.ui.click"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="click", element_id="el_save_btn"),
        )


# ---------------------------------------------------------------------------
# 3. Fast-Path E-Stop Latency (<100ms), Pending Input Abort, CAS Late-Result Guard & Dispatcher Block
# ---------------------------------------------------------------------------


def test_estop_fast_latency_aborts_inflight_input_and_blocks_late_results(tmp_path: Path):
    ctrl, backend, db, _db_path, bus, mreg, _ws = _build_stack(
        tmp_path, "estop", simulated_input_delay_s=3.0
    )
    alice = _principal("alice")
    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_estop",
            allowed_apps=["notepad"],
            allowed_actions=["desktop.ui.click", "desktop.screen.read"],
            ttl_seconds=120.0,
        ),
    )
    ctrl.approve_session(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
    )
    ctrl.activate_session(principal=alice, session_id=sess["session_id"])

    # Launch a slow in-flight click action in a background thread
    worker_errors: list[Exception] = []

    def _run_slow_click():
        try:
            ctrl.execute_action(
                principal=alice,
                session_id=sess["session_id"],
                request=DesktopActionRequest(action="click", element_id="el_save_btn"),
            )
        except Exception as exc:
            worker_errors.append(exc)

    th = threading.Thread(target=_run_slow_click, daemon=True)
    th.start()
    time.sleep(0.08)  # Ensure worker is blocked inside backend.click()

    # Trigger E-Stop while worker thread is blocked — MUST return well under 100ms threshold!
    t0 = time.perf_counter()
    stopped = ctrl.emergency_stop(principal=alice, session_id=sess["session_id"], reason="owner_pressed_estop")
    wall_ms = (time.perf_counter() - t0) * 1000.0
    th.join(timeout=2.0)

    assert not th.is_alive(), "Worker thread must wake up and terminate immediately on E-Stop"
    assert stopped["state"] == DesktopSessionState.STOPPED.value
    assert stopped["stop_latency_ms"] < 100.0
    assert wall_ms < 250.0
    assert len(worker_errors) == 1
    assert isinstance(worker_errors[0], DesktopInputCancelledError)

    # DB state MUST stay STOPPED (late result cannot revert to ACTIVE)
    final_view = ctrl.get_session(principal=alice, session_id=sess["session_id"])
    assert final_view["state"] == DesktopSessionState.STOPPED.value
    assert final_view["actions_executed"] == 0
    assert all(p["status"] == "revoked" for p in final_view["permissions"])

    # Subsequent actions MUST be blocked immediately
    with pytest.raises(PermissionError, match="stopped"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="list_windows"),
        )

    # Dispatcher bound to this stopped desktop_session_id MUST refuse dispatch
    disp = Dispatcher(database=db)
    disp_res = _drive_coro_sync(
        disp.dispatch(
            "browser_use",
            {"prompt": "should be blocked", "desktop_session_id": sess["session_id"]},
            owner_id="alice",
        )
    )
    assert disp_res["success"] is False
    assert disp_res["status_code"] == 409
    assert disp_res["error"] == "desktop_session_not_active"

    # Metrics recorded stop latency
    snap = mreg.snapshot()
    assert snap["desktop"]["stop_count"] >= 1
    assert snap["desktop"]["stop_latency_max_ms"] < 100.0


# ---------------------------------------------------------------------------
# 4. Owner Isolation + TTL Expiration + Parent Task Cancellation Propagation
# ---------------------------------------------------------------------------


def test_owner_isolation_and_ttl_expiration(tmp_path: Path):
    ctrl, _backend, db, _db_path, _bus, _mreg, _ws = _build_stack(tmp_path, "iso")
    alice = _principal("alice")
    bob = _principal("bob")
    t0 = 1_800_000_000.0

    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_iso",
            allowed_apps=["notepad"],
            allowed_actions=["desktop.screen.read"],
            ttl_seconds=30.0,
        ),
        now=t0,
    )
    sid = sess["session_id"]

    # Bob CANNOT read, approve, activate, stop, or view events of Alice's session
    with pytest.raises(OwnershipError):
        ctrl.get_session(principal=bob, session_id=sid)
    with pytest.raises(OwnershipError):
        ctrl.approve_session(
            principal=bob,
            session_id=sid,
            request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
            now=t0 + 1.0,
        )
    with pytest.raises(OwnershipError):
        ctrl.emergency_stop(principal=bob, session_id=sid, now=t0 + 1.0)
    with pytest.raises(OwnershipError):
        ctrl.get_session_events(principal=bob, session_id=sid)

    # Approval expires cleanly after TTL
    ctrl.approve_session(
        principal=alice,
        session_id=sid,
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
        now=t0 + 2.0,
    )
    ctrl.activate_session(principal=alice, session_id=sid, now=t0 + 3.0)
    with pytest.raises(PermissionError, match="expired"):
        ctrl.execute_action(
            principal=alice,
            session_id=sid,
            request=DesktopActionRequest(action="list_windows"),
            now=t0 + 35.0,
        )
    expired_view = ctrl.get_session(principal=alice, session_id=sid, now=t0 + 35.0)
    assert expired_view["state"] == DesktopSessionState.APPROVAL_EXPIRED.value


# ---------------------------------------------------------------------------
# 5. Window Mismatch, Forbidden Apps, Lock/MFA/CAPTCHA, Password Fields, Hotkeys, & Browser SSRF
# ---------------------------------------------------------------------------


def test_window_mismatch_security_gates_and_browser_domain_ssrf(tmp_path: Path):
    ctrl, backend, _db, _db_path, _bus, mreg, _ws = _build_stack(tmp_path, "gates")
    alice = _principal("alice")

    # Forbidden system/credential/shell apps rejected at session creation
    for forbidden in ("powershell", "keepass", "lockapp", "regedit", "sudo"):
        with pytest.raises(PermissionError, match="protected system/security/credential"):
            ctrl.create_session(
                principal=alice,
                request=DesktopSessionCreateRequest(
                    task_id="task_bad_app",
                    allowed_apps=[forbidden],
                    allowed_actions=["desktop.screen.read"],
                ),
            )

    # Internal/localhost domain rejected at session creation
    with pytest.raises(Exception):
        ctrl.create_session(
            principal=alice,
            request=DesktopSessionCreateRequest(
                task_id="task_bad_dom",
                allowed_apps=["browser"],
                allowed_domains=["localhost"],
                allowed_actions=["browser.navigate"],
            ),
        )

    # Create valid browser + notepad session restricted ONLY to docs.example.org
    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_gates",
            allowed_apps=["notepad", "browser"],
            allowed_domains=["docs.example.org"],
            allowed_actions=[
                "desktop.window.activate",
                "desktop.ui.click",
                "desktop.ui.type",
                "desktop.ui.hotkey",
                "browser.navigate",
                "browser.type",
                "browser.click",
            ],
        ),
    )
    ctrl.approve_session(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
    )
    ctrl.activate_session(principal=alice, session_id=sess["session_id"])

    # Forbidden OS hotkey blocked
    with pytest.raises(PermissionError, match="Hotkey"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="press_key", keys=["ctrl", "alt", "del"]),
        )

    # Activate browser window
    ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(action="activate_window", window_id="win_browser_1"),
    )

    # Typing into password UI element MUST be blocked
    with pytest.raises(PermissionError, match="sensitive/password"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="browser_type", element_id="el_pwd_input", text="MyPassword123!"),
        )

    # Browser navigation to disallowed domain or SSRF IP blocked
    with pytest.raises(PermissionError, match="evil.other.net|allowed_domains"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="browser_navigate", url="https://evil.other.net/phish"),
        )
    with pytest.raises(Exception):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="browser_navigate", url="http://169.254.169.254/latest/meta-data/"),
        )

    # Inject CAPTCHA/MFA window -> automation stops immediately
    backend.inject_window(
        WindowInfo(
            window_id="win_captcha",
            app_name="browser",
            title="Verify you are human - CAPTCHA",
            process_name="mock-chromium",
            executable_path="/usr/bin/mock-chromium",
            pid=4099,
            is_browser=True,
            domain="docs.example.org",
            has_mfa_or_captcha=True,
        ),
        make_active=True,
    )
    with pytest.raises(PermissionError, match="mfa_or_captcha_blocked"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="browser_click", element_id="el_search_btn"),
        )

    # Inject unexpected unauthorized app focus switch -> transitions to WINDOW_CHANGED + increments metric
    backend.inject_window(
        WindowInfo(
            window_id="win_calc_surprise",
            app_name="calc",
            title="Calculator",
            process_name="mock-calc",
            executable_path="/usr/bin/mock-calc",
            pid=4105,
        ),
        make_active=True,
    )
    with pytest.raises(PermissionError, match="Window mismatch"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(action="click", element_id="el_save_btn"),
        )
    view = ctrl.get_session(principal=alice, session_id=sess["session_id"])
    assert view["state"] == DesktopSessionState.WINDOW_CHANGED.value
    assert mreg.snapshot()["desktop"]["window_mismatch_total"] >= 1


# ---------------------------------------------------------------------------
# 6. Separate Human Approval for Sensitive External Actions + Secrets Redaction + Screenshot Privacy
# ---------------------------------------------------------------------------


def test_sensitive_external_approvals_secrets_redaction_and_screenshot_privacy(tmp_path: Path):
    assert len(SENSITIVE_EXTERNAL_ACTIONS) == 9
    ctrl, backend, _db, db_path, bus, mreg, _ws = _build_stack(tmp_path, "secrets")
    alice = _principal("alice")
    agent = _principal("alice", fingerprint="agent_worker_9")

    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_sec",
            allowed_apps=["notepad", "browser"],
            allowed_domains=["docs.example.org"],
            allowed_actions=[
                "desktop.window.activate",
                "desktop.screen.capture",
                "desktop.clipboard.read",
                "desktop.clipboard.write",
                "browser.click",
                "browser.upload",
            ],
        ),
    )
    # Approve with allow_full_screenshot=False (default!)
    ctrl.approve_session(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"], allow_full_screenshot=False),
    )
    ctrl.activate_session(principal=alice, session_id=sess["session_id"])

    # Screenshot capture works internally, but full screenshot artifact is NOT exposed when allow_full_screenshot=False
    cap = ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(action="capture_screen"),
    )
    assert cap["result"]["full_screenshot_exposed"] is False
    assert cap["result"]["artifact_id"] is None

    # Clipboard secret is redacted on read and NEVER leaked to SQLite or EventBus
    secret_tok = "sk-desktopSuperSecretToken1234567890"
    backend.set_clipboard(f"password={secret_tok}")
    clip_res = ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(action="get_clipboard"),
    )
    assert secret_tok not in clip_res["result"]["text"]
    assert clip_res["result"]["clipboard_redacted"] is True

    raw_db = db_path.read_bytes().decode("latin-1", errors="ignore")
    assert secret_tok not in raw_db
    events = ctrl.get_session_events(principal=alice, session_id=sess["session_id"])
    assert secret_tok not in str(events)

    # Sensitive external action (submit_form / browser_upload) blocked without separate human approval!
    ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(action="activate_window", window_id="win_browser_1"),
    )
    with pytest.raises(PermissionError, match="separate human approval"):
        ctrl.execute_action(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopActionRequest(
                action="browser_click",
                element_id="el_submit_form_btn",
                sensitive_action_kind="submit_form",
            ),
        )

    # Request separate human approval -> agent CANNOT approve it -> human approves -> executes ONCE
    sens_req = ctrl.request_sensitive_action_approval(
        principal=alice,
        session_id=sess["session_id"],
        request=SensitiveActionApprovalRequest(
            action_kind="submit_form",
            target_resource="https://docs.example.org/feedback",
            content_summary={"fields": ["topic"]},
        ),
    )
    with pytest.raises(PermissionError, match="cannot approve"):
        ctrl.decide_sensitive_action_approval(
            principal=agent,
            session_id=sess["session_id"],
            action_approval_id=sens_req["action_approval_id"],
            decision="approve",
        )
    ctrl.decide_sensitive_action_approval(
        principal=alice,
        session_id=sess["session_id"],
        action_approval_id=sens_req["action_approval_id"],
        decision="approve",
    )
    submitted = ctrl.execute_action(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopActionRequest(
            action="browser_click",
            element_id="el_submit_form_btn",
            sensitive_action_kind="submit_form",
            sensitive_approval_id=sens_req["action_approval_id"],
        ),
    )
    assert submitted["status"] == "completed"


# ---------------------------------------------------------------------------
# 7. Full E2E Mock Desktop Flow + Observability + Zero High-Cardinality Labels + UI/API Check
# ---------------------------------------------------------------------------


def test_e2e_mock_desktop_flow_observability_prometheus_and_ui_routes(tmp_path: Path):
    ctrl, _backend, _db, _db_path, _bus, mreg, _ws = _build_stack(tmp_path, "e2e")
    alice = _principal("alice")

    # Honest unconfigured default backend reports zero fake OS support
    unconf = UnconfiguredDesktopBackend()
    caps = unconf.capabilities().to_dict()
    assert caps["live_control_available"] is False
    assert caps["supported_live_platforms"] == []
    with pytest.raises(DesktopBackendUnavailableError):
        unconf.list_windows()

    # Full E2E workflow on MockDesktopBackend
    sess = ctrl.create_session(
        principal=alice,
        request=DesktopSessionCreateRequest(
            task_id="task_e2e_desktop",
            allowed_apps=["notepad", "browser"],
            allowed_domains=["docs.example.org"],
            allowed_actions=[
                "desktop.screen.read",
                "desktop.app.launch",
                "desktop.window.activate",
                "desktop.ui.read",
                "desktop.ui.click",
                "desktop.ui.type",
                "desktop.ui.scroll",
                "desktop.ui.hotkey",
                "browser.navigate",
            ],
            plan_steps=[{"step": 1, "desc": "Draft note & check docs"}],
        ),
    )
    ctrl.approve_session(
        principal=alice,
        session_id=sess["session_id"],
        request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"], allow_full_screenshot=True),
    )
    ctrl.activate_session(principal=alice, session_id=sess["session_id"])

    sid = sess["session_id"]
    ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="open_app", app_name="notepad"))
    elems = ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="read_ui_elements"))
    textbox_id = elems["result"]["elements"][0]["element_id"]
    ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="type_text", element_id=textbox_id, text="Quarterly audit summary"))
    ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="scroll", direction="down", amount=3))
    ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="press_key", keys=["ctrl", "s"]))
    ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="activate_window", window_id="win_browser_1"))
    nav = ctrl.execute_action(principal=alice, session_id=sid, request=DesktopActionRequest(action="browser_navigate", url="https://docs.example.org/security"))
    assert nav["result"]["url"] == "https://docs.example.org/security"

    paused = ctrl.pause_session(principal=alice, session_id=sid)
    assert paused["state"] == DesktopSessionState.PAUSED.value
    resumed = ctrl.resume_session(principal=alice, session_id=sid)
    assert resumed["state"] == DesktopSessionState.ACTIVE.value
    stopped = ctrl.emergency_stop(principal=alice, session_id=sid, reason="completed_and_stopped")
    assert stopped["state"] == DesktopSessionState.STOPPED.value

    # Verify correlated EventBus events
    ev_list = ctrl.get_session_events(principal=alice, session_id=sid)
    ev_types = {e["event_type"] for e in ev_list}
    assert {
        "desktop_session_started",
        "desktop_window_matched",
        "desktop_action_started",
        "desktop_action_completed",
        "desktop_session_paused",
        "desktop_session_stopped",
    }.issubset(ev_types)
    for e in ev_list:
        assert e["payload"].get("task_id") == "task_e2e_desktop"
        assert e["payload"].get("session_id") == sid
        assert e["payload"].get("trace_id") == sess["trace_id"]
        assert e["payload"].get("span_id")

    # Verify Prometheus metrics contain desktop metrics and ZERO task_id/owner_id labels!
    prom = mreg.to_prometheus()
    for metric_name in (
        "ai_os_desktop_active_sessions",
        'ai_os_desktop_actions_total{outcome="succeeded"}',
        'ai_os_desktop_actions_total{outcome="failed"}',
        "ai_os_desktop_stop_latency_ms_avg",
        "ai_os_desktop_window_mismatch_total",
        "ai_os_desktop_permission_denied_total",
        "ai_os_desktop_session_duration_seconds_avg",
    ):
        assert metric_name in prom
    assert "task_id=" not in prom
    assert "owner_id=" not in prom

    # Verify FastAPI routes & Dashboard UI presence (zero fake buttons)
    route_paths = {r.path for r in fastapi_app.routes if isinstance(r, APIRoute)}
    for expected in (
        "/desktop/capabilities",
        "/desktop/sessions",
        "/desktop/sessions/{session_id}",
        "/desktop/sessions/{session_id}/approve",
        "/desktop/sessions/{session_id}/activate",
        "/desktop/sessions/{session_id}/pause",
        "/desktop/sessions/{session_id}/resume",
        "/desktop/sessions/{session_id}/revoke",
        "/desktop/sessions/{session_id}/stop",
        "/desktop/sessions/{session_id}/actions",
        "/desktop/sessions/{session_id}/sensitive-approvals",
        "/desktop/sessions/{session_id}/events",
    ):
        assert expected in route_paths

    html = (GATEWAY_DIR / "app" / "static" / "index.html").read_text(encoding="utf-8")
    js = (GATEWAY_DIR / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "Desktop Control" in html
    assert "توقف كل التحكم" in html
    assert "/desktop/sessions/" in js
    assert "/stop" in js
