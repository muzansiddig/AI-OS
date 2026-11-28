"""Hardened Scoped Access Security Verification Suite (Phases 3 & 4).

Verifies all mandatory local-computer, browser, network, process, secret, and approval boundaries
using 100% isolated tmp_path workspaces and offline mocks (zero live network or host modifications):
1. Least-privilege starter scopes vs deferred high-risk scopes (deny-by-default).
2. Workspace jail blocking outside-workspace paths, Recycle Bin/Trash, OS system dirs, browser profiles, and credentials.
3. Network allowlist & internal-host blocking (localhost, private IPs, metadata, .local) unless BOTH
   `network.internal` scope AND explicit `allow_internal_hosts` authorization are granted.
4. SSRF & HTTP redirect blocking to disallowed destination domains or internal IPs (including SafeWebResearchEngine
   `allowed_domains` and `max_requests` enforcement).
5. Isolated ephemeral browser profile, zero credential/password/cookie/OTP/payment submission on untrusted pages,
   and `allow_external_storage=False` / `allow_external_sharing=False`.
6. Strict command allowlist blocking unregistered shell, privileged, package-install, firewall, and daemon commands.
7. Active child process tracking via `ProcessTracker`, timeout & cooperative cancellation enforcement,
   zero lingering PIDs after exit, plus honest `detect_process_privilege_posture()`.
8. Zero secret leakage into logs, EventBus events, SQLite tables, or prompts.
9. Expiring action-bound approvals tied to user, task_id, run_id, target, and exact content;
   invalidation on mutation; explicit block of agent/worker self-approval; separation of search vs sensitive approvals.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "gateway"
BROWSER_SVC_DIR = REPO_ROOT / "services" / "browser-use"
for _p in (str(REPO_ROOT), str(GATEWAY_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from app.artifacts.manager import ArtifactManager
from app.connectors.email_connector import MockEmailConnector
from app.connectors.form_connector import (
    FormChallengeError,
    MockFormConnector,
    assert_no_sensitive_form_credentials,
)
from app.connectors.secret_store import InMemorySecretStore
from app.observability.event_bus import ExecutionEventBus
from app.orchestration.tool_executor import LocalToolExecutor
from app.orchestration.workflow_manager import (
    WorkflowAppManager,
    WorkflowPlanRequest,
    WorkflowStepSpec,
)
from app.security.auth import (
    DEFERRED_HIGH_RISK_SCOPES,
    DEFAULT_SCOPES,
    LEAST_PRIVILEGE_STARTER_SCOPES,
    Principal,
)
from app.security.sandbox import (
    CommandPolicyError,
    detect_process_privilege_posture,
    process_tracker,
    run_allowlisted_subprocess,
    validate_allowlisted_test_command,
)
from app.security.url_validator import (
    NetworkAccessPolicy,
    URLSecurityError,
    validate_redirect,
    validate_url,
)
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation
from app.storage.database import Database
from services.common.service_runtime import ServiceExecutionError


def _load_web_research_module():
    path = BROWSER_SVC_DIR / "app" / "web_research.py"
    spec = importlib.util.spec_from_file_location("hardened_web_research", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hardened_web_research"] = mod
    spec.loader.exec_module(mod)
    return mod


def _drive_coro_sync(coro):
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine suspended unexpectedly in synchronous test double")


def _principal(
    owner_id: str,
    extra_scopes: set[str] | None = None,
    *,
    custom_scopes: set[str] | None = None,
    fingerprint: str | None = None,
) -> Principal:
    scopes = frozenset(custom_scopes) if custom_scopes is not None else (DEFAULT_SCOPES | frozenset(extra_scopes or set()))
    return Principal(
        owner_id=owner_id,
        scopes=scopes,
        token_fingerprint=fingerprint or f"fp_{owner_id}",
    )


def _build_workflow_stack(tmp_path: Path, name: str = "hardened", *, approval_ttl_seconds: float = 300.0):
    ws_root = tmp_path / f"ws_{name}"
    ws_root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / f"{name}.db"
    db = Database(db_path)
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    executor = LocalToolExecutor(workspace_root=ws_root, database=db, artifact_mgr=arts, event_bus=bus)
    secrets = InMemorySecretStore({"mail_cred": "sk-live-secret-token-9876543210abcdef"})
    email_conn = MockEmailConnector(inbox=[], secret_store=secrets)
    form_policy = NetworkAccessPolicy(allowed_domains=frozenset({"forms.trusted.example"}))
    form_conn = MockFormConnector(network_policy=form_policy)

    def _web_search(query: str, urls: list[str] | None):
        return {
            "summary": f"Safe read-only findings for {query}",
            "sources": [
                {
                    "title": "Trusted Docs",
                    "url": "https://docs.trusted.example/guide",
                    "collected_at": time.time(),
                    "snippet": "Bounded read-only excerpt.",
                    "source_tool": "browser_use.web_research",
                    "trusted": False,
                }
            ],
        }

    mgr = WorkflowAppManager(
        database=db,
        tool_executor=executor,
        artifact_mgr=arts,
        event_bus=bus,
        secret_store=secrets,
        email_connector=email_conn,
        form_connector=form_conn,
        web_researcher=_web_search,
        approval_ttl_seconds=approval_ttl_seconds,
    )
    return mgr, db, db_path, bus, executor, email_conn, form_conn, secrets


# ---------------------------------------------------------------------------
# 1. Least-Privilege Starter Scopes vs Deferred High-Risk Scopes
# ---------------------------------------------------------------------------


def test_least_privilege_starter_scopes_and_deferred_high_risk_denial(tmp_path: Path):
    # Starter scopes MUST be enabled by default
    assert LEAST_PRIVILEGE_STARTER_SCOPES.issubset(DEFAULT_SCOPES)
    # EVERY deferred high-risk scope MUST be excluded from DEFAULT_SCOPES
    overlap = DEFAULT_SCOPES & DEFERRED_HIGH_RISK_SCOPES
    assert overlap == frozenset(), f"High-risk scopes must never be default: {overlap}"

    expected_deferred = {
        "filesystem.home.read",
        "process.shell.free",
        "network.internal",
        "browser.fill_form",
        "email.send",
        "payments.execute",
        "publish.deploy",
        "system.package.install",
        "system.env.modify",
        "system.privileged.exec",
    }
    assert expected_deferred.issubset(DEFERRED_HIGH_RISK_SCOPES)

    # Default principal CANNOT execute email_send, form_fill, publish, purchase, or delete steps
    mgr, *_ = _build_workflow_stack(tmp_path, "scopes")
    default_user = _principal("alice")

    for step_type, params in [
        ("email_send", {"recipient": "bob@example.org", "subject": "Hi", "body": "Test"}),
        ("form_fill", {"form_url": "https://forms.trusted.example/apply", "fields": {"name": "Alice"}}),
        ("publish", {"target": "https://blog.example.org"}),
        ("purchase", {"item": "plan"}),
        ("delete", {"resource": "bucket"}),
    ]:
        req = WorkflowPlanRequest(
            objective=f"Attempt unauthorized {step_type}",
            steps=[WorkflowStepSpec(step_id="s1", objective=step_type, step_type=step_type, params=params)],
            user_provided_data={"name": "Alice"},
        )
        with pytest.raises(PermissionError):
            mgr.start_workflow(principal=default_user, request=req)


# ---------------------------------------------------------------------------
# 2. Workspace Jail: Outside-Workspace, Trash, System, Browser Profile, Credentials
# ---------------------------------------------------------------------------


def test_workspace_jail_blocks_outside_trash_system_browser_and_credentials(tmp_path: Path):
    allowed = tmp_path / "allowed_ws"
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("do not read", encoding="utf-8")
    jail = WorkspaceJail(allowed)

    # Outside workspace paths (relative traversal & absolute outside)
    for bad_path in (
        "../outside_secret.txt",
        "../../etc/passwd",
        str(outside),
        # Trash / Recycle Bin
        "$Recycle.Bin/deleted.txt",
        ".Trash/old.txt",
        ".local/share/Trash/files/doc.txt",
        # OS system folders
        "Windows/System32/drivers/etc/hosts",
        "etc/passwd",
        "etc/shadow",
        # Personal browser profiles & credential stores
        "AppData/Local/Google/Chrome/User Data/Default/Login Data",
        ".mozilla/firefox/profile/cookies.sqlite",
        "AppData/Roaming/Microsoft/Credentials/vault",
        # Secrets & SSH keys
        ".ssh/id_rsa",
        ".aws/credentials",
        ".env",
        "private.pem",
        "vault.kdbx",
    ):
        with pytest.raises(WorkspaceViolation, match="."):
            jail.resolve_path(bad_path)

    # Inside workspace normal file succeeds
    ok = jail.resolve_path("src/app.py")
    assert ok == (allowed / "src" / "app.py").resolve()


# ---------------------------------------------------------------------------
# 3. Network Allowlist & Internal Host Blocking (Dual-Gate Authorization)
# ---------------------------------------------------------------------------


def test_network_policy_blocks_unregistered_internal_hosts_and_enforces_dual_gate():
    public_resolver = lambda h: ["93.184.216.34"]
    policy = NetworkAccessPolicy(
        allowed_domains=frozenset({"docs.python.org", "*.trusted.example"}),
        allowed_endpoints=frozenset({"https://docs.python.org/3/", "https://api.trusted.example/v1/"}),
        allow_internal_hosts=frozenset({"127.0.0.1", "localhost"}),
    )

    # Allowed public domain + endpoint succeeds
    assert (
        validate_url(
            "https://docs.python.org/3/library/pathlib.html",
            resolver=public_resolver,
            policy=policy,
            has_internal_scope=False,
        )
        == "https://docs.python.org/3/library/pathlib.html"
    )
    assert (
        validate_url(
            "https://api.trusted.example/v1/items",
            resolver=public_resolver,
            policy=policy,
            has_internal_scope=False,
        )
        == "https://api.trusted.example/v1/items"
    )

    # Unregistered public domain or disallowed endpoint path blocked
    with pytest.raises(URLSecurityError, match="allowlist"):
        validate_url("https://evil.example.net/data", resolver=public_resolver, policy=policy)
    with pytest.raises(URLSecurityError, match="endpoints allowlist"):
        validate_url("https://docs.python.org/admin/secret", resolver=public_resolver, policy=policy)

    # Disallowed protocol blocked
    with pytest.raises(URLSecurityError, match="scheme"):
        validate_url("file:///C:/Windows/win.ini", resolver=public_resolver, policy=policy)

    # Internal hosts & metadata blocked WITHOUT network.internal scope even if in allow_internal_hosts
    for internal_url in (
        "http://localhost:8000/status",
        "http://127.0.0.1:8000/status",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.10/admin",
        "http://intranet.local/api",
    ):
        with pytest.raises(URLSecurityError):
            validate_url(internal_url, resolver=public_resolver, policy=policy, has_internal_scope=False)

    # Even WITH network.internal scope, an UNREGISTERED internal IP/host is STILL blocked
    for unregistered_internal in (
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/internal",
        "http://db.internal/query",
    ):
        with pytest.raises(URLSecurityError):
            validate_url(unregistered_internal, resolver=public_resolver, policy=policy, has_internal_scope=True)

    # ONLY when BOTH network.internal scope AND allow_internal_hosts match (and endpoint matches) is it permitted
    local_ep_policy = NetworkAccessPolicy(
        allowed_domains=frozenset({"docs.python.org"}),
        allowed_endpoints=frozenset({"http://127.0.0.1:8000/health"}),
        allow_internal_hosts=frozenset({"127.0.0.1"}),
    )
    assert (
        validate_url(
            "http://127.0.0.1:8000/health",
            resolver=public_resolver,
            policy=local_ep_policy,
            has_internal_scope=True,
        )
        == "http://127.0.0.1:8000/health"
    )


# ---------------------------------------------------------------------------
# 4. SSRF & Redirect Blocking to Disallowed Domain or Internal IP
# ---------------------------------------------------------------------------


def test_ssrf_and_redirect_blocked_by_validator_and_web_research():
    public_resolver = lambda h: ["93.184.216.34"]
    rebinding_resolver = lambda h: ["127.0.0.1"] if h == "rebind.trusted.example" else ["93.184.216.34"]
    policy = NetworkAccessPolicy(allowed_domains=frozenset({"*.trusted.example"}))

    # Redirect from allowed domain to disallowed external domain is blocked
    with pytest.raises(URLSecurityError, match="allowlist"):
        validate_redirect(
            "https://docs.trusted.example/start",
            "https://attacker.evil.org/steal",
            resolver=public_resolver,
            policy=policy,
        )

    # Redirect from allowed domain to cloud metadata / loopback IP is blocked
    with pytest.raises(URLSecurityError):
        validate_redirect(
            "https://docs.trusted.example/start",
            "http://169.254.169.254/latest/meta-data/",
            resolver=public_resolver,
            policy=policy,
        )

    # DNS rebinding to loopback IP is blocked even for an allowlisted domain
    with pytest.raises(URLSecurityError, match="non-public IP"):
        validate_url(
            "https://rebind.trusted.example/page",
            resolver=rebinding_resolver,
            policy=policy,
        )

    # SafeWebResearchEngine enforces allowed_domains & max_requests without any real network call
    wr = _load_web_research_module()
    fetched: list[str] = []

    async def _fake_robots(_url: str, _timeout: float) -> bool:
        return True

    async def _fake_fetcher(url: str, _cfg, _timeout: float):
        fetched.append(url)
        return wr.PageFetchOutcome(
            url=url,
            status_code=200,
            content_type="text/html",
            body_text=f"<html><title>Page {len(fetched)}</title><body>Trusted info from {url}</body></html>",
            bytes_read=80,
            truncated=False,
        )

    engine = wr.SafeWebResearchEngine(page_fetcher=_fake_fetcher, robots_checker=_fake_robots)
    cfg = wr.WebResearchConfig(
        allowed_domains=("docs.trusted.example",),
        max_pages=5,
        max_requests=1,
        respect_robots_txt=True,
    )
    result = _drive_coro_sync(
        engine.research(
            prompt="Check allowlist and request cap",
            urls=[
                "https://untrusted.other.org/leak",
                "https://docs.trusted.example/page-1",
                "https://docs.trusted.example/page-2",
            ],
            config=cfg,
        )
    )
    assert fetched == ["https://docs.trusted.example/page-1"]
    assert len(result["sources"]) == 1
    codes = {b["code"] for b in result["blocked_sources"]}
    assert "domain_not_allowed" in codes
    assert "max_requests_exceeded" in codes


# ---------------------------------------------------------------------------
# 5. Browser Profile Isolation & Blocking Credential/Login Submission
# ---------------------------------------------------------------------------


def test_form_connector_enforces_isolated_profile_and_blocks_credential_submission():
    policy = NetworkAccessPolicy(allowed_domains=frozenset({"forms.trusted.example"}))
    connector = MockFormConnector(network_policy=policy)

    # Disallowed domain rejected before form fill
    with pytest.raises(URLSecurityError):
        connector.prepare_form(
            owner_id="alice",
            form_url="https://phishing.other.org/form",
            user_fields={"name": "Alice"},
        )

    # Sensitive credential / login / MFA / cookie / payment fields ALWAYS blocked
    for bad_fields in (
        {"username": "alice", "password": "secret"},
        {"otp_code": "123456"},
        {"mfa": "999000"},
        {"session_cookie": "abc=123"},
        {"credit_card": "4111111111111111"},
        {"cvv": "123"},
        {"ssn": "123-45-6789"},
    ):
        with pytest.raises(FormChallengeError) as exc_info:
            assert_no_sensitive_form_credentials(bad_fields)
        assert exc_info.value.challenge_type == "sensitive_credential_gate"

        with pytest.raises(FormChallengeError):
            connector.prepare_form(
                owner_id="alice",
                form_url="https://forms.trusted.example/contact",
                user_fields=bad_fields,
            )

    # Safe non-credential form returns isolated ephemeral profile and disallows external storage/sharing
    preview = connector.prepare_form(
        owner_id="alice",
        form_url="https://forms.trusted.example/contact",
        user_fields={"full_name": "Alice", "topic": "Security Audit"},
    )
    assert preview["browser_profile"] == "isolated_ephemeral"
    assert preview["cookies_returned"] is False
    assert preview["allow_external_storage"] is False
    assert preview["allow_external_sharing"] is False
    assert preview["submitted"] is False


# ---------------------------------------------------------------------------
# 6. Strict Command Allowlist Blocks Shell, Privileged, Package, Firewall & Daemon Commands
# ---------------------------------------------------------------------------


def test_command_allowlist_blocks_unregistered_shell_privileged_and_system_commands(tmp_path: Path):
    ws = tmp_path / "ws_cmd"
    ws.mkdir(parents=True, exist_ok=True)

    forbidden_commands = [
        ["sudo", "apt", "install", "curl"],
        ["pip", "install", "malicious-pkg"],
        ["python", "-m", "pip", "install", "requests"],
        ["npm", "install", "-g", "something"],
        ["netsh", "advfirewall", "set", "allprofiles", "state", "off"],
        ["schtasks", "/create", "/tn", "backdoor"],
        ["bash", "-c", "whoami"],
        ["powershell", "-Command", "Get-Process"],
        ["cmd", "/c", "dir"],
        ["git", "push", "origin", "main"],
        ["python", "-c", "import os; print(os.environ)"],
        ["python", "arbitrary_script.py"],
        ["python", "-m", "http.server", "8080"],
        ["python", "-m", "pytest", "../outside_test.py"],
        ["python", "-m", "pytest", ".ssh/id_rsa"],
    ]
    for cmd in forbidden_commands:
        with pytest.raises(CommandPolicyError):
            validate_allowlisted_test_command(cmd, ws)

    # Allowed test command passes validation
    normalized = validate_allowlisted_test_command(["python", "-m", "compileall", "-q", "."], ws)
    assert normalized[1:3] == ["-m", "compileall"]


# ---------------------------------------------------------------------------
# 7. Child Process Tracking, Timeout, Cooperative Cancellation & Zero Orphan PIDs
# ---------------------------------------------------------------------------


def test_process_tracker_enforces_timeout_cancellation_and_zero_lingering_pids(tmp_path: Path):
    ws = tmp_path / "ws_proc"
    ws.mkdir(parents=True, exist_ok=True)
    # Create an allowlisted unittest module that sleeps long enough to be observed and terminated
    slow_test = ws / "test_slow_child.py"
    slow_test.write_text(
        "import time, unittest\n"
        "class SlowCase(unittest.TestCase):\n"
        "    def test_sleep(self):\n"
        "        time.sleep(10.0)\n",
        encoding="utf-8",
    )

    # 7a. Timeout terminates child and unregisters PID cleanly
    observed_pids_timeout: list[int] = []
    stop_poll = threading.Event()

    def _poller(out: list[int]):
        while not stop_poll.is_set():
            pids = process_tracker.active_pids()
            if pids:
                out.extend(pids)
            time.sleep(0.02)

    t1 = threading.Thread(target=_poller, args=(observed_pids_timeout,), daemon=True)
    t1.start()
    try:
        res_timeout = run_allowlisted_subprocess(
            ["python", "-m", "unittest", "test_slow_child.py"],
            cwd=ws,
            timeout=0.35,
        )
    finally:
        stop_poll.set()
        t1.join(timeout=2.0)

    assert res_timeout.timed_out is True
    assert res_timeout.passed is False
    assert res_timeout.returncode == 124
    assert len(observed_pids_timeout) > 0, "ProcessTracker must observe active child PID while running"
    assert process_tracker.active_pids() == []

    # 7b. Cooperative cancel_event terminates child immediately and leaves zero active PIDs
    cancel_ev = threading.Event()
    observed_pids_cancel: list[int] = []

    def _cancel_once_seen():
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            pids = process_tracker.active_pids()
            if pids:
                observed_pids_cancel.extend(pids)
                cancel_ev.set()
                return
            time.sleep(0.02)
        cancel_ev.set()

    t2 = threading.Thread(target=_cancel_once_seen, daemon=True)
    t2.start()
    res_cancel = run_allowlisted_subprocess(
        ["python", "-m", "unittest", "test_slow_child.py"],
        cwd=ws,
        timeout=10.0,
        cancel_event=cancel_ev,
    )
    t2.join(timeout=2.0)

    assert res_cancel.cancelled is True
    assert res_cancel.passed is False
    assert res_cancel.returncode == 130
    assert len(observed_pids_cancel) > 0
    assert process_tracker.active_pids() == []

    # 7c. Honest process privilege posture reporting
    posture = detect_process_privilege_posture()
    assert isinstance(posture["elevated_admin_or_root"], bool)
    assert posture["recommended_posture"] == "limited_user_process"


# ---------------------------------------------------------------------------
# 8. Zero Secret Leakage Across SQLite, EventBus, and Repr
# ---------------------------------------------------------------------------


def test_zero_secret_leakage_in_sqlite_events_and_secret_store(tmp_path: Path):
    mgr, db, db_path, bus, _exec, email_conn, _form, secrets = _build_workflow_stack(tmp_path, "secrets")
    secret_val = "sk-live-secret-token-9876543210abcdef"
    assert secret_val not in repr(secrets)

    user = _principal("alice", extra_scopes={"email.send"})
    req = WorkflowPlanRequest(
        objective="Send status note using opaque credential_ref only",
        steps=[
            WorkflowStepSpec(
                step_id="s_send",
                objective="Send status email",
                step_type="email_send",
                params={
                    "recipient": "team@trusted.example",
                    "subject": "Weekly update",
                    "body": "All checks passed.",
                    "credential_ref": "mail_cred",
                },
            )
        ],
    )
    paused = mgr.start_workflow(principal=user, request=req)
    assert paused["state"] == "WAITING_FOR_APPROVAL"

    done = mgr.decide_workflow_approval(
        principal=user,
        task_id=paused["task_id"],
        approval_id=paused["pending_approval"]["approval_id"],
        decision="approve",
    )
    assert done["state"] == "COMPLETED"
    assert len(email_conn.sent) == 1

    # Raw SQLite file bytes & EventBus history MUST NOT contain the resolved secret value
    raw_db_text = db_path.read_bytes().decode("latin-1", errors="ignore")
    assert secret_val not in raw_db_text
    events = bus.get_history("alice", done["run_id"])
    assert secret_val not in str(events)

    # Raw secret embedded directly in workflow params MUST be rejected fail-closed
    bad_req = WorkflowPlanRequest(
        objective="Attempt passing raw password in params",
        steps=[
            WorkflowStepSpec(
                step_id="s_bad",
                objective="Draft email",
                step_type="email_draft",
                params={"recipient": "a@example.org", "subject": "x", "body": "y", "password": "MyRawPassword123!"},
            )
        ],
    )
    with pytest.raises(ValueError, match="Raw credential"):
        mgr.start_workflow(principal=user, request=bad_req)


# ---------------------------------------------------------------------------
# 9. Action-Bound Approval: Expiry, Target/Content/run_id Mutation, No Self-Approval, Scope Separation
# ---------------------------------------------------------------------------


def test_approvals_expire_invalidate_on_mutation_block_self_approval_and_separate_search_from_send(tmp_path: Path):
    mgr, _db, _db_path, _bus, _exec, email_conn, _form, _sec = _build_workflow_stack(
        tmp_path, "approvals", approval_ttl_seconds=60.0
    )
    user = _principal("alice", extra_scopes={"email.send"})
    t0 = 1_800_000_000.0

    # 9a. Workflow with read-only search + sensitive email_send: search completes, send pauses separately
    req = WorkflowPlanRequest(
        objective="Research then send approved summary",
        steps=[
            WorkflowStepSpec(step_id="s_search", objective="Search docs", step_type="web_search", params={"query": "security"}),
            WorkflowStepSpec(
                step_id="s_send",
                objective="Send summary",
                step_type="email_send",
                dependencies=["s_search"],
                params={"recipient": "reviewer@trusted.example", "subject": "Report", "body": "Approved text"},
            ),
        ],
    )
    paused = mgr.start_workflow(principal=user, request=req, now=t0)
    assert paused["state"] == "WAITING_FOR_APPROVAL"
    assert paused["results"]["s_search"]["success"] is True
    assert len(email_conn.sent) == 0

    # 9b. Agent / background worker self-approval MUST be rejected even with matching owner_id
    agent_principal = _principal("alice", extra_scopes={"email.send"}, fingerprint="agent_executor_01")
    with pytest.raises(PermissionError, match="cannot approve their own"):
        mgr.decide_workflow_approval(
            principal=agent_principal,
            task_id=paused["task_id"],
            approval_id=paused["pending_approval"]["approval_id"],
            decision="approve",
            now=t0 + 5.0,
        )
    assert len(email_conn.sent) == 0

    # 9c. Action hash is bound to run_id, target, and exact content — any change invalidates approval
    h_orig = mgr.compute_sensitive_action_hash(
        owner_id="alice",
        task_id=paused["task_id"],
        run_id=paused["run_id"],
        step_id="s_send",
        step_type="email_send",
        action_payload={"recipient": "reviewer@trusted.example", "subject": "Report", "body": "Approved text", "attachments": [], "credential_ref": None},
    )
    h_diff_run = mgr.compute_sensitive_action_hash(
        owner_id="alice",
        task_id=paused["task_id"],
        run_id="run_different_attempt",
        step_id="s_send",
        step_type="email_send",
        action_payload={"recipient": "reviewer@trusted.example", "subject": "Report", "body": "Approved text", "attachments": [], "credential_ref": None},
    )
    assert h_orig != h_diff_run

    # Mutating recipient after approval creation invalidates approval and sends nothing
    with pytest.raises(ValueError, match="invalidated"):
        mgr.decide_workflow_approval(
            principal=user,
            task_id=paused["task_id"],
            approval_id=paused["pending_approval"]["approval_id"],
            decision="approve",
            override_payload={
                "recipient": "attacker@evil.example",
                "subject": "Report",
                "body": "Approved text",
                "attachments": [],
                "credential_ref": None,
            },
            now=t0 + 10.0,
        )
    assert len(email_conn.sent) == 0

    # 9d. Expired approval after TTL is rejected and sends nothing
    paused2 = mgr.start_workflow(principal=user, request=req, now=t0)
    with pytest.raises(ValueError, match="expired"):
        mgr.decide_workflow_approval(
            principal=user,
            task_id=paused2["task_id"],
            approval_id=paused2["pending_approval"]["approval_id"],
            decision="approve",
            now=t0 + 61.0,
        )
    assert len(email_conn.sent) == 0


# ---------------------------------------------------------------------------
# 10. Independent Granular Permissions in LocalToolExecutor (Read vs Write vs Test vs Network)
# ---------------------------------------------------------------------------


def test_local_tool_executor_enforces_independent_granular_scopes(tmp_path: Path):
    ws = tmp_path / "ws_granular"
    ws.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "granular.db")
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    executor = LocalToolExecutor(workspace_root=ws, database=db, artifact_mgr=arts, event_bus=bus)

    # Seed a readable file inside alice's workspace using a writer principal
    writer = _principal("alice", custom_scopes={"filesystem.workspace.write"})
    w_res = executor.execute(
        tool_name="workspace_write_file",
        arguments={"path": "notes.txt", "content": "hello"},
        principal=writer,
    )
    assert w_res.success is True

    # Writer WITHOUT read scope CANNOT read files, and WITHOUT process.allowlisted.test CANNOT run tests
    assert executor.execute(
        tool_name="workspace_read_file",
        arguments={"path": "notes.txt"},
        principal=writer,
    ).success is False
    assert executor.execute(
        tool_name="sandbox_run_tests",
        arguments={"cwd": ".", "command": ["python", "-m", "compileall", "-q", "."]},
        principal=writer,
    ).success is False
    assert executor.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "proj",
            "changes": {"a.py": "x = 1\n"},
            "test_command": ["python", "-m", "compileall", "-q", "."],
        },
        principal=writer,
    ).success is False

    # Reader ONLY can read files, CANNOT write files, run tests, or call web_fetch_safe
    reader = _principal("alice", custom_scopes={"filesystem.workspace.read"})
    assert executor.execute(
        tool_name="workspace_read_file",
        arguments={"path": "notes.txt"},
        principal=reader,
    ).success is True
    assert executor.execute(
        tool_name="workspace_write_file",
        arguments={"path": "blocked.txt", "content": "no"},
        principal=reader,
    ).success is False
    assert executor.execute(
        tool_name="web_fetch_safe",
        arguments={"url": "https://docs.trusted.example/page"},
        principal=reader,
    ).success is False

    # Network-only principal CANNOT read or write workspace files
    net_only = _principal("alice", custom_scopes={"network.search.read"})
    assert executor.execute(
        tool_name="workspace_read_file",
        arguments={"path": "notes.txt"},
        principal=net_only,
    ).success is False
    assert executor.execute(
        tool_name="workspace_write_file",
        arguments={"path": "blocked2.txt", "content": "no"},
        principal=net_only,
    ).success is False


# ---------------------------------------------------------------------------
# 11. LocalToolExecutor web_fetch_safe Enforces NetworkAccessPolicy & Redirect Blocking
# ---------------------------------------------------------------------------


def test_local_tool_web_fetch_enforces_domain_allowlist_and_blocks_disallowed_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import app.orchestration.tool_executor as te_mod

    ws = tmp_path / "ws_fetch"
    ws.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "fetch.db")
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    policy = NetworkAccessPolicy(
        allowed_domains=frozenset({"docs.trusted.example"}),
        max_redirects=2,
        max_response_bytes=4096,
    )
    executor = LocalToolExecutor(
        workspace_root=ws,
        database=db,
        artifact_mgr=arts,
        event_bus=bus,
        network_policy=policy,
    )
    net_user = _principal("alice", custom_scopes={"network.search.read"})

    # Stub DNS resolver so no real DNS lookup occurs
    monkeypatch.setattr(
        "app.security.url_validator._default_resolver",
        lambda host: ["93.184.216.34"],
    )

    # Disallowed domain blocked before any HTTP call
    bad_domain = executor.execute(
        tool_name="web_fetch_safe",
        arguments={"url": "https://evil.unlisted.example/secret"},
        principal=net_user,
    )
    assert bad_domain.success is False
    assert "allowlist" in (bad_domain.error or "")

    # Mock httpx.get to return a 302 redirect from allowed domain -> disallowed external domain
    class _FakeResp:
        def __init__(self, status_code: int, headers: dict[str, str] | None = None, content: bytes = b""):
            self.status_code = status_code
            self.headers = headers or {}
            self.content = content

    monkeypatch.setattr(
        te_mod.httpx,
        "get",
        lambda url, **kwargs: _FakeResp(302, {"location": "https://attacker.evil.org/steal"}),
    )
    redir_res = executor.execute(
        tool_name="web_fetch_safe",
        arguments={"url": "https://docs.trusted.example/start"},
        principal=net_user,
    )
    assert redir_res.success is False
    assert "allowlist" in (redir_res.error or "")


# ---------------------------------------------------------------------------
# 12. Phase 3 Staging Promotion Blocks Agent Self-Approval, run_id Mismatch, and Expiry
# ---------------------------------------------------------------------------


def test_phase3_staging_promotion_blocks_self_approval_run_mismatch_and_expiry(tmp_path: Path):
    import json as _json

    ws = tmp_path / "ws_stage_sec"
    ws.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / "stage_sec.db")
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    executor = LocalToolExecutor(
        workspace_root=ws,
        database=db,
        artifact_mgr=arts,
        event_bus=bus,
        approval_ttl_seconds=120.0,
    )

    user = _principal("alice")
    stage_res = executor.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "demo_pkg",
            "changes": {"hello.py": "def greet():\n    return 'ok'\n"},
            "test_command": ["python", "-m", "compileall", "-q", "."],
        },
        principal=user,
        task_id="task_stage_1",
        run_id="run_stage_1",
        trace_id="tr_stage_1",
    )
    assert stage_res.success is True
    stage_id = stage_res.output["stage_id"]
    diff_hash = stage_res.output["diff_hash"]

    # 12a. Agent self-approval MUST be blocked
    agent = _principal("alice", fingerprint="agent_coder_99")
    self_res = executor.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": stage_id, "approved": True, "expected_diff_hash": diff_hash},
        principal=agent,
        task_id="task_stage_1",
        run_id="run_stage_1",
    )
    assert self_res.success is False
    assert "cannot approve their own" in (self_res.error or "")

    # 12b. Mismatched run_id MUST be rejected
    wrong_run = executor.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": stage_id, "approved": True, "expected_diff_hash": diff_hash},
        principal=user,
        task_id="task_stage_1",
        run_id="run_other_attempt",
    )
    assert wrong_run.success is False
    assert "run_id mismatch" in (wrong_run.error or "")

    # 12c. Expired staging approval MUST be rejected and NOT modify target_dir
    manifest_path = ws / "owners" / "alice" / "staging" / stage_id / ".stage_manifest.json"
    mdata = _json.loads(manifest_path.read_text(encoding="utf-8"))
    mdata["expires_at"] = time.time() - 5.0
    manifest_path.write_text(_json.dumps(mdata), encoding="utf-8")

    expired_res = executor.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": stage_id, "approved": True, "expected_diff_hash": diff_hash},
        principal=user,
        task_id="task_stage_1",
        run_id="run_stage_1",
    )
    assert expired_res.success is False
    assert "expired" in (expired_res.error or "")
    assert not (ws / "owners" / "alice" / "demo_pkg" / "hello.py").exists()
