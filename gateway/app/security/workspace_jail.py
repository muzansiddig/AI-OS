"""Canonical workspace boundary enforcement and full-filesystem integrity snapshotting."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

_STRICT_OWNER_RE = re.compile(r"^[a-z0-9_-]{2,64}$")


def normalize_owner_id(owner_id: str) -> str:
    """Map any principal owner_id to a collision-free, NTFS-safe directory slug.

    Exact lowercase `[a-z0-9_-]{2,64}` IDs stay clean (`alice`, `local_user`).
    Any uppercase, punctuation, or non-ASCII variant receives a deterministic SHA-256
    suffix so `Alice` and `alice!` can NEVER collide with `alice` on Windows NTFS.
    """
    raw = (owner_id or "").strip()
    if _STRICT_OWNER_RE.fullmatch(raw):
        return raw
    base = re.sub(r"[^a-z0-9_-]+", "_", raw.lower()).strip("_")[:32] or "owner"
    digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:8]
    return f"{base}_{digest}"

PROTECTED_PATH_PREFIXES = (
    ".git",
    ".env",
    ".github/workflows",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    "$recycle.bin",
    ".trash",
    ".local/share/trash",
    "logs",
    "runtime_data",
    "windows/system32",
    "etc/shadow",
    "etc/passwd",
    "appdata/roaming/microsoft/credentials",
    "appdata/local/google/chrome/user data",
    ".mozilla/firefox",
)

_PROTECTED_FILENAMES = {
    ".ephemeral_key",
    ".netrc",
    ".pypirc",
    ".npmrc",
    "ai_os.db",
    "ai_os.db-wal",
    "ai_os.db-shm",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "known_hosts",
    "authorized_keys",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "secrets.toml",
}

_PROTECTED_SECRET_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
)

# Paths protecting AI-OS permissions, security policies, sandbox, and security test suites from agent self-modification
_SELF_PROTECTED_WRITE_SEGMENTS = (
    "app/security/",
    "gateway/app/security/",
    "services/common/service_runtime.py",
    ".github/workflows/",
)

_SELF_PROTECTED_FILENAMES = {
    "policy.py",
    "auth.py",
    "sandbox.py",
    "workspace_jail.py",
    "url_validator.py",
    "service_runtime.py",
    "test_execution_security.py",
    "test_security_boundaries.py",
    "test_batch2_policy_dag_and_verification.py",
}

_WINDOWS_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

_SNAPSHOT_SKIP_DIRS = {".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}


class WorkspaceViolation(PermissionError):
    """Raised when a path escapes the permitted workspace or touches a protected location."""


class WorkspaceJail:
    """Enforces canonical filesystem containment within an explicit root directory."""

    def __init__(self, allowed_root: Path | str) -> None:
        self.root = Path(allowed_root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve_path(self, candidate: Path | str, *, allow_protected: bool = False) -> Path:
        raw = str(candidate).strip()
        if not raw or "\x00" in raw:
            raise WorkspaceViolation("Empty or null-byte path is not permitted.")
        if raw.startswith(("\\\\", "//")) or (os.name != "nt" and re.match(r"^[A-Za-z]:[/\\]", raw)):
            raise WorkspaceViolation(f"External drive or UNC path is not permitted: '{raw}'.")

        path_obj = Path(raw)
        if not path_obj.is_absolute():
            resolved = (self.root / path_obj).resolve()
        else:
            resolved = path_obj.resolve()

        if not resolved.is_relative_to(self.root):
            raise WorkspaceViolation(
                f"Path escapes allowed workspace boundary: '{raw}' is outside '{self.root}'."
            )

        # Check Windows reserved device names on every component inside workspace
        rel = resolved.relative_to(self.root)
        for part in rel.parts:
            stem = part.split(".", 1)[0].lower()
            if stem in _WINDOWS_RESERVED_NAMES:
                raise WorkspaceViolation(f"Reserved OS device name not permitted: '{part}'.")

        if not allow_protected and rel.parts:
            rel_posix = rel.as_posix().lower()
            if is_protected_relative_path(rel_posix):
                raise WorkspaceViolation(f"Access to protected path is denied: '{rel.as_posix()}'.")

        return resolved

    def ensure_directory(self, candidate: Path | str | None) -> Path:
        if not candidate:
            return self.root
        resolved = self.resolve_path(candidate)
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    def resolve_owner_path(self, owner_id: str, candidate: Path | str) -> Path:
        """Resolve a path while enforcing collision-free multi-principal isolation."""
        owner_slug = normalize_owner_id(owner_id)
        resolved = self.resolve_path(candidate)
        rel = resolved.relative_to(self.root)
        parts = rel.parts
        if parts and parts[0].lower() == "projects":
            raise WorkspaceViolation(
                f"Access denied: unpartitioned legacy directory '{rel.as_posix()}' is restricted. "
                f"Use owners/{owner_slug}/projects/."
            )
        if len(parts) >= 2 and parts[0].lower() == "owners" and parts[1].lower() != owner_slug.lower():
            raise WorkspaceViolation(
                f"Access denied: path '{rel.as_posix()}' belongs to a different principal."
            )
        return resolved


def is_protected_relative_path(rel_path: str) -> bool:
    """Return True if a relative path targets .git, hooks, .env, workflows, logs, internal DBs, SSH keys, or credential files."""
    normalized = rel_path.replace("\\", "/").strip("/").lower()
    if not normalized:
        return False
    parts = normalized.split("/")
    # Block .env, .env.* (except .env.example), SSH keys, keystores, and internal runtime DB / key files anywhere in tree
    for part in parts:
        if part == ".env" or (part.startswith(".env.") and part != ".env.example"):
            return True
        if part in _PROTECTED_FILENAMES:
            return True
        if part.startswith("service-account") and part.endswith(".json"):
            return True
        if any(part.endswith(sfx) for sfx in _PROTECTED_SECRET_SUFFIXES):
            return True
    # Block any SQLite database/WAL/SHM file inside top-level internal data/ directory
    if len(parts) >= 2 and parts[0] == "data" and (
        parts[-1].endswith(".db") or parts[-1].endswith(".db-wal") or parts[-1].endswith(".db-shm")
    ):
        return True
    for prefix in PROTECTED_PATH_PREFIXES:
        if normalized == prefix or normalized.startswith(f"{prefix}/"):
            return True
    if ".git/" in normalized or normalized.endswith("/.git"):
        return True
    return False


def is_self_protected_write_path(rel_path: str) -> bool:
    """Return True if a write targets security policies, permissions, sandbox guards, or security tests."""
    normalized = rel_path.replace("\\", "/").strip("/").lower()
    if not normalized:
        return False
    if is_protected_relative_path(normalized):
        return True
    for seg in _SELF_PROTECTED_WRITE_SEGMENTS:
        if normalized == seg.rstrip("/") or normalized.startswith(seg) or f"/{seg}" in normalized:
            return True
    filename = normalized.rsplit("/", 1)[-1]
    if filename in _SELF_PROTECTED_FILENAMES:
        return True
    if filename.startswith("test_") and ("security" in filename or "policy" in filename or "sandbox" in filename):
        return True
    return False


def snapshot_filesystem(root: Path | str, *, include_git_metadata: bool = True) -> dict[str, str]:
    """Hash all regular files under `root` (including hidden/ignored files and .git/hooks).

    Used to detect filesystem modifications beyond tracked Git files.
    """
    base = Path(root).resolve()
    hashes: dict[str, str] = {}

    for current, dirs, files in os.walk(base, topdown=True, followlinks=False):
        cur_path = Path(current)
        rel_dir = cur_path.relative_to(base).as_posix() if cur_path != base else ""

        filtered_dirs: list[str] = []
        for d in sorted(dirs):
            if d in _SNAPSHOT_SKIP_DIRS:
                continue
            if d == ".git" and not include_git_metadata:
                continue
            # Inside .git, monitor hooks, config, HEAD, info/exclude (skip huge objects/pack)
            if rel_dir == ".git" and d in {"objects", "logs"}:
                continue
            filtered_dirs.append(d)
        dirs[:] = filtered_dirs

        for filename in sorted(files):
            file_path = cur_path / filename
            if file_path.is_symlink():
                rel = file_path.relative_to(base).as_posix()
                hashes[rel] = f"SYMLINK:{os.readlink(file_path)}"
                continue
            rel = file_path.relative_to(base).as_posix()
            digest = hashlib.sha256()
            try:
                with file_path.open("rb") as fh:
                    while chunk := fh.read(65536):
                        digest.update(chunk)
                hashes[rel] = digest.hexdigest()
            except OSError:
                hashes[rel] = "UNREADABLE"
    return hashes


def diff_filesystem_snapshots(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    """Return created, modified, and deleted relative paths between two filesystem snapshots."""
    before_keys = set(before.keys())
    after_keys = set(after.keys())
    created = sorted(after_keys - before_keys)
    deleted = sorted(before_keys - after_keys)
    modified = sorted(k for k in (before_keys & after_keys) if before[k] != after[k])
    return {"created": created, "modified": modified, "deleted": deleted}
