"""Scoped Desktop & Browser Visual Control Permissions, Approval Binding, and Secret Redaction.

Security Invariants:
- All 18 desktop/browser control permissions are DISABLED by default and NEVER included in DEFAULT_SCOPES.
- Every permission is persisted independently in SQLite with explicit scope_type (app|window|domain|workspace),
  scope_value, owner_id, and expires_at.
- Agents/workers can NEVER self-approve, grant themselves permissions, extend TTL, or expand scope from
  prompts, web pages, emails, or agent outputs.
- General desktop session approval NEVER covers sensitive external actions (send_email, send_message,
  submit_form, purchase_or_pay, delete, publish, share_file, download_or_upload_file, auth_or_logout).
- Passwords, PINs, OTP/MFA codes, cookies, lock screens, and credential stores are NEVER read, typed,
  automated, or persisted into logs, events, artifacts, or prompts.
"""

from __future__ import annotations

import hashlib
import json
import re
from enum import Enum
from typing import Any

from app.memory.sanitizer import sanitize_memory_text

# 18 Independent Desktop & Browser Control Permissions (ALL disabled by default!)
DESKTOP_PERMISSIONS: frozenset[str] = frozenset(
    {
        "desktop.screen.read",
        "desktop.screen.capture",
        "desktop.app.launch",
        "desktop.window.activate",
        "desktop.window.close",
        "desktop.ui.read",
        "desktop.ui.click",
        "desktop.ui.type",
        "desktop.ui.scroll",
        "desktop.ui.hotkey",
        "desktop.clipboard.read",
        "desktop.clipboard.write",
        "desktop.file.choose",
        "browser.navigate",
        "browser.click",
        "browser.type",
        "browser.download",
        "browser.upload",
    }
)

VALID_SCOPE_TYPES: frozenset[str] = frozenset({"app", "window", "domain", "workspace"})

# Sensitive external actions that ALWAYS require a separate per-action human approval
SENSITIVE_EXTERNAL_ACTIONS: frozenset[str] = frozenset(
    {
        "send_email",
        "send_message",
        "submit_form",
        "purchase_or_pay",
        "delete",
        "publish",
        "share_file",
        "download_or_upload_file",
        "auth_or_logout",
    }
)

# Canonical mapping from desktop controller action -> required DB permission
ACTION_TO_PERMISSION: dict[str, str] = {
    "list_windows": "desktop.screen.read",
    "get_active_window": "desktop.screen.read",
    "capture_screen": "desktop.screen.capture",
    "list_apps": "desktop.screen.read",
    "open_app": "desktop.app.launch",
    "activate_window": "desktop.window.activate",
    "close_window": "desktop.window.close",
    "read_ui_elements": "desktop.ui.read",
    "click": "desktop.ui.click",
    "type_text": "desktop.ui.type",
    "scroll": "desktop.ui.scroll",
    "press_key": "desktop.ui.hotkey",
    "get_clipboard": "desktop.clipboard.read",
    "set_clipboard": "desktop.clipboard.write",
    "choose_file": "desktop.file.choose",
    "browser_navigate": "browser.navigate",
    "browser_click": "browser.click",
    "browser_type": "browser.type",
    "browser_download": "browser.download",
    "browser_upload": "browser.upload",
}

# Actions that automatically require a separate sensitive external approval
ACTION_TO_SENSITIVE_KIND: dict[str, str] = {
    "browser_download": "download_or_upload_file",
    "browser_upload": "download_or_upload_file",
}

# Strictly read-only public web research mode (no form fill, no clicks, no typing, no uploads/downloads)
READ_ONLY_RESEARCH_ACTIONS: frozenset[str] = frozenset(
    {
        "list_windows",
        "get_active_window",
        "capture_screen",
        "read_ui_elements",
        "scroll",
        "browser_navigate",
        "list_apps",
    }
)

READ_ONLY_RESEARCH_PERMISSIONS: frozenset[str] = frozenset(
    {
        "desktop.screen.read",
        "desktop.screen.capture",
        "desktop.ui.read",
        "desktop.ui.scroll",
        "browser.navigate",
    }
)


class DesktopSessionState(str, Enum):
    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    APPROVAL_REVOKED = "APPROVAL_REVOKED"
    FAILED = "FAILED"
    NO_MATCH = "NO_MATCH"
    WINDOW_CHANGED = "WINDOW_CHANGED"
    APP_LIMIT_REACHED = "APP_LIMIT_REACHED"


TERMINAL_DESKTOP_STATES: frozenset[str] = frozenset(
    {
        DesktopSessionState.STOPPED.value,
        DesktopSessionState.APPROVAL_EXPIRED.value,
        DesktopSessionState.APPROVAL_REVOKED.value,
        DesktopSessionState.FAILED.value,
        DesktopSessionState.APP_LIMIT_REACHED.value,
    }
)

# Forbidden system / security / credential apps or processes that desktop automation must NEVER control
FORBIDDEN_SYSTEM_APPS: frozenset[str] = frozenset(
    {
        "lockapp",
        "logonui",
        "credentialuibroker",
        "consent",
        "uac",
        "keepass",
        "1password",
        "bitwarden",
        "lastpass",
        "keychain",
        "seahorse",
        "gnome-keyring",
        "regedit",
        "mmc",
        "powershell",
        "cmd",
        "bash",
        "sh",
        "sudo",
        "su",
        "taskmgr",
        "secpol",
        "gpedit",
        "wf",
        "firewall",
    }
)

_SENSITIVE_FIELD_RE = re.compile(
    r"\b(?:password|passwd|passcode|pin|otp|mfa|2fa|totp|verification[ _-]?code|security[ _-]?code|"
    r"cookie|cookies|session[ _-]?token|api[ _-]?key|secret|private[ _-]?key|credit[ _-]?card|"
    r"card[ _-]?number|cvv|cvc|ssn|social[ _-]?security)\b",
    re.I,
)

_CHALLENGE_TITLE_RE = re.compile(
    r"\b(?:lock\s*screen|windows\s*security|user\s*account\s*control|sign\s*in|log\s*in|"
    r"two-factor|multi-factor|captcha|verify\s*you\s*are\s*human|cloudflare|paywall|"
    r"subscribe\s*to\s*read|password\s*manager|credential|keychain|vault)\b",
    re.I,
)

_SENSITIVE_HOTKEY_COMBOS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ctrl", "alt", "delete"),
        ("ctrl", "alt", "del"),
        ("win", "l"),
        ("meta", "l"),
        ("cmd", "q"),
        ("alt", "f4"),
        ("win", "r"),
        ("win", "x"),
    }
)

_AGENT_FINGERPRINT_PREFIXES = (
    "agent",
    "self_approval",
    "job_worker",
    "system_internal",
    "worker",
    "bot_",
    "llm_",
)


def assert_human_approver(token_fingerprint: str | None) -> None:
    """Reject any approval attempt originating from an agent, background worker, or internal system token."""
    fp = (token_fingerprint or "").strip().lower()
    if not fp or fp.startswith(_AGENT_FINGERPRINT_PREFIXES):
        raise PermissionError(
            "Agents, LLMs, and background workers cannot approve desktop sessions, grant permissions, or extend TTL."
        )


def validate_requested_permissions(permissions: list[str]) -> list[str]:
    """Validate that every requested permission is a known desktop/browser permission."""
    cleaned: list[str] = []
    for p in permissions:
        perm = str(p).strip()
        if perm not in DESKTOP_PERMISSIONS:
            raise ValueError(f"Unknown or unsupported desktop permission: '{perm}'.")
        if perm not in cleaned:
            cleaned.append(perm)
    return cleaned


def is_forbidden_app(app_name: str | None, process_name: str | None = None, executable_path: str | None = None) -> bool:
    """Block lock screen, UAC/elevation dialogs, password managers, shells, and system security apps."""
    for raw in (app_name or "", process_name or "", executable_path or ""):
        low = raw.strip().lower().replace("\\", "/")
        if not low:
            continue
        base = low.rsplit("/", 1)[-1]
        stem = base[:-4] if base.endswith(".exe") else base
        if stem in FORBIDDEN_SYSTEM_APPS:
            return True
        if any(bad in low for bad in ("/system32/consent", "/system32/logonui", "credentialuibroker", "lockapp")):
            return True
    return False


def is_sensitive_ui_element(
    *,
    element_id: str | None = None,
    label: str | None = None,
    role: str | None = None,
    is_password: bool = False,
    is_sensitive: bool = False,
) -> bool:
    """Return True if a UI element is a password/PIN/MFA/cookie/card/credential input."""
    if is_password or is_sensitive:
        return True
    if (role or "").strip().lower() in {"password", "password_field", "credential"}:
        return True
    hay = f"{element_id or ''} {label or ''} {role or ''}"
    return bool(_SENSITIVE_FIELD_RE.search(hay))


def is_sensitive_window_or_challenge(
    *,
    title: str | None = None,
    app_name: str | None = None,
    process_name: str | None = None,
    executable_path: str | None = None,
    is_lock_screen: bool = False,
    has_mfa_or_captcha: bool = False,
    has_paywall: bool = False,
) -> tuple[bool, str]:
    """Detect lock screen, UAC, MFA, CAPTCHA, paywall, credential manager, or login wall."""
    if is_lock_screen:
        return True, "lock_screen_blocked"
    if has_mfa_or_captcha:
        return True, "mfa_or_captcha_blocked"
    if has_paywall:
        return True, "paywall_blocked"
    if is_forbidden_app(app_name, process_name, executable_path):
        return True, "forbidden_system_or_credential_app"
    if title and _CHALLENGE_TITLE_RE.search(title):
        return True, "sensitive_window_or_challenge_detected"
    return False, ""


def is_forbidden_hotkey(keys: list[str]) -> bool:
    """Block OS lock/run/system-escape hotkeys like Ctrl+Alt+Del, Win+R, Win+L, Alt+F4."""
    norm = tuple(sorted(str(k).strip().lower() for k in keys if str(k).strip()))
    for bad in _SENSITIVE_HOTKEY_COMBOS:
        if tuple(sorted(bad)) == norm:
            return True
    return False


def redact_desktop_text(text: str | None) -> str:
    """Redact potential credentials, passwords, cookies, and API keys before logging/storing."""
    if not text:
        return ""
    cleaned, _ = sanitize_memory_text(str(text))
    if _SENSITIVE_FIELD_RE.search(cleaned):
        cleaned = re.sub(
            r"(?i)((?:password|passwd|pin|otp|mfa|cookie|token|secret|api[_-]?key|cvv|ssn)\s*[:=]\s*)([^\s,;\"']+)",
            r"\1[REDACTED]",
            cleaned,
        )
    return cleaned


def compute_desktop_approval_digest(
    *,
    owner_id: str,
    task_id: str,
    run_id: str,
    allowed_apps: list[str],
    allowed_domains: list[str],
    allowed_actions: list[str],
    expires_at: float,
    plan_steps: list[dict[str, Any]],
    session_mode: str = "strict_scoped",
) -> str:
    """Compute a deterministic SHA-256 digest binding desktop approval to user, run, scope, TTL, and plan."""
    canonical: dict[str, Any] = {
        "owner_id": str(owner_id),
        "task_id": str(task_id),
        "run_id": str(run_id),
        "allowed_apps": sorted(str(a).strip().lower() for a in allowed_apps if str(a).strip()),
        "allowed_domains": sorted(str(d).strip().lower() for d in allowed_domains if str(d).strip()),
        "allowed_actions": sorted(str(p).strip() for p in allowed_actions if str(p).strip()),
        "expires_at": round(float(expires_at), 3),
        "plan_steps": plan_steps,
    }
    if session_mode != "strict_scoped":
        canonical["session_mode"] = str(session_mode)
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compute_sensitive_action_digest(
    *,
    owner_id: str,
    session_id: str,
    task_id: str,
    run_id: str,
    action_kind: str,
    target_resource: str,
    content_summary: dict[str, Any],
) -> str:
    """Compute deterministic SHA-256 digest for a separate human approval of a sensitive external action."""
    canonical = {
        "owner_id": str(owner_id),
        "session_id": str(session_id),
        "task_id": str(task_id),
        "run_id": str(run_id),
        "action_kind": str(action_kind),
        "target_resource": str(target_resource),
        "content_summary": content_summary,
    }
    blob = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
