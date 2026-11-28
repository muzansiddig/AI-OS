"""Local-first authentication, authorization, internal service tokens, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable

from fastapi import Depends, HTTPException, Request, status

from app.config import settings

# Least-privilege starter scopes (enabled by default for bounded local + read-only web work).
# Desktop visual control permissions (DESKTOP_PERMISSIONS) are strictly opt-in per approved session and NEVER in DEFAULT_SCOPES.
LEAST_PRIVILEGE_STARTER_SCOPES = frozenset(
    {
        "filesystem.workspace.read",
        "filesystem.workspace.write",
        "process.allowlisted.test",
        "network.search.read",
        "browser.read",
        "browser.search",
    }
)

# Explicitly deferred high-risk scopes (NEVER granted by default; require explicit delegation + approval)
DEFERRED_HIGH_RISK_SCOPES = frozenset(
    {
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
)

# Granular Phase 4 capability permissions (read & draft enabled by default; sensitive actions opt-in + approval-gated)
SAFE_READ_DRAFT_SCOPES = (
    LEAST_PRIVILEGE_STARTER_SCOPES
    | frozenset(
        {
            "files.create",
            "code.run_allowlisted_tests",
            "email.read",
            "email.draft",
        }
    )
)

SENSITIVE_ACTION_SCOPES = (
    DEFERRED_HIGH_RISK_SCOPES
    | frozenset(
        {
            "files.upload",
            "app.submit",
            "app.publish",
            "app.purchase",
            "app.delete",
        }
    )
)

ALL_GRANULAR_SCOPES = SAFE_READ_DRAFT_SCOPES | SENSITIVE_ACTION_SCOPES

DEFAULT_SCOPES = (
    frozenset(
        {
            "chat",
            "memory",
            "tasks",
            "approvals",
            "artifacts",
            "services",
            "self_improvement",
        }
    )
    | SAFE_READ_DRAFT_SCOPES
)


@dataclass(frozen=True)
class Principal:
    """Authenticated caller identity independent of client-supplied session IDs."""

    owner_id: str
    scopes: frozenset[str]
    token_fingerprint: str

    def has_scope(self, scope: str) -> bool:
        return "*" in self.scopes or scope in self.scopes


def _fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:12]


class AuthManager:
    """Manages local API keys, multi-principal mapping, and internal service tokens."""

    def __init__(
        self,
        api_key: str | None = None,
        api_keys_raw: str | None = None,
        internal_token: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._principals: dict[str, tuple[str, Principal]] = {}
        self._generated_local_key: str | None = None
        self._internal_token: str = internal_token or settings.internal_service_token
        self.configure(api_key=api_key, api_keys_raw=api_keys_raw, internal_token=self._internal_token)

    def configure(
        self,
        api_key: str | None = None,
        api_keys_raw: str | None = None,
        internal_token: str | None = None,
    ) -> None:
        with self._lock:
            self._principals.clear()
            self._generated_local_key = None
            if internal_token:
                self._internal_token = internal_token

            effective_single = api_key if api_key is not None else settings.api_key
            effective_multi = api_keys_raw if api_keys_raw is not None else settings.api_keys_raw

            if effective_single:
                self._register("local_user", effective_single, DEFAULT_SCOPES)

            if effective_multi:
                for entry in effective_multi.split(","):
                    entry = entry.strip()
                    if not entry or ":" not in entry:
                        continue
                    parts = entry.split(":")
                    owner_id = parts[0].strip()
                    secret = parts[1].strip()
                    if not owner_id or not secret:
                        continue
                    if len(parts) >= 3 and parts[2].strip():
                        scopes = frozenset(s.strip() for s in parts[2].split("|") if s.strip())
                    else:
                        scopes = DEFAULT_SCOPES
                    self._register(owner_id, secret, scopes)

            if not self._principals:
                # Never fall back to a hardcoded secret; generate a strong ephemeral key.
                ephemeral = secrets.token_urlsafe(32)
                self._generated_local_key = ephemeral
                self._register("local_user", ephemeral, DEFAULT_SCOPES)

    def _register(self, owner_id: str, secret: str, scopes: frozenset[str]) -> None:
        fp = _fingerprint(secret)
        self._principals[fp] = (
            secret,
            Principal(owner_id=owner_id, scopes=scopes, token_fingerprint=fp),
        )

    @property
    def ephemeral_local_key(self) -> str | None:
        """Returns the auto-generated key only if no env key was supplied."""
        return self._generated_local_key

    @property
    def internal_token(self) -> str:
        return self._internal_token

    def authenticate_token(self, token: str | None) -> Principal | None:
        if not token or not isinstance(token, str):
            return None
        candidate = token.strip()
        if not candidate:
            return None
        with self._lock:
            # Constant-time scan across registered tokens so timing does not leak existence
            matched: Principal | None = None
            for secret, principal in self._principals.values():
                if hmac.compare_digest(candidate.encode("utf-8"), secret.encode("utf-8")):
                    matched = principal
            return matched

    def verify_internal_token(self, token: str | None) -> bool:
        if not token or not self._internal_token:
            return False
        return hmac.compare_digest(token.strip().encode("utf-8"), self._internal_token.encode("utf-8"))

    def get_current_scopes_for_owner(self, owner_id: str) -> frozenset[str] | None:
        """Return union of currently active scopes for `owner_id`, or None if owner has no active key (revoked)."""
        with self._lock:
            found = False
            active_scopes: set[str] = set()
            for _secret, principal in self._principals.values():
                if principal.owner_id == owner_id:
                    found = True
                    active_scopes.update(principal.scopes)
            return frozenset(active_scopes) if found else None

    @staticmethod
    def extract_token_from_headers(authorization: str | None, api_key_header: str | None) -> str | None:
        if authorization:
            parts = authorization.strip().split(" ", 1)
            if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
                return parts[1].strip()
        if api_key_header and api_key_header.strip():
            return api_key_header.strip()
        return None


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter with idle-bucket eviction (bounded RAM)."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0, max_keys: int = 4096) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1.0, window_seconds)
        self.max_keys = max(16, int(max_keys))
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
        self._last_evict: float = 0.0

    def evict_expired(self, now: float | None = None) -> int:
        """Remove empty/expired rate-limit buckets so idle client keys cannot grow memory unboundedly."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        removed = 0
        with self._lock:
            for k in list(self._buckets.keys()):
                bucket = self._buckets[k]
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if not bucket:
                    del self._buckets[k]
                    removed += 1
            self._last_evict = ts
        return removed

    def check(self, key: str, now: float | None = None) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        ts = now if now is not None else time.monotonic()
        cutoff = ts - self.window_seconds
        with self._lock:
            if (ts - self._last_evict) >= self.window_seconds or len(self._buckets) >= self.max_keys:
                for k in list(self._buckets.keys()):
                    b = self._buckets[k]
                    while b and b[0] <= cutoff:
                        b.popleft()
                    if not b:
                        del self._buckets[k]
                # Hard safety cap if thousands of unique keys arrive inside a single window
                if len(self._buckets) >= self.max_keys and key not in self._buckets:
                    oldest_key = min(self._buckets.keys(), key=lambda k: self._buckets[k][-1] if self._buckets[k] else 0.0)
                    del self._buckets[oldest_key]
                self._last_evict = ts

            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(0.1, self.window_seconds - (ts - bucket[0]))
                return False, retry_after
            bucket.append(ts)
            return True, 0.0

    def tracked_keys(self) -> int:
        with self._lock:
            return len(self._buckets)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self._last_evict = 0.0


auth_manager = AuthManager()
rate_limiter = SlidingWindowRateLimiter(max_requests=settings.rate_limit_rpm, window_seconds=60.0)


def require_principal(required_scope: str | None = None) -> Callable[..., Principal]:
    """FastAPI dependency enforcing authentication, scope authorization, and rate limiting."""

    def _dependency(request: Request) -> Principal:
        token = AuthManager.extract_token_from_headers(
            request.headers.get("authorization"),
            request.headers.get("x-api-key"),
        )
        principal = auth_manager.authenticate_token(token)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required. Provide Authorization: Bearer <token> or X-API-Key.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if required_scope and not principal.has_scope(required_scope):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission scope: '{required_scope}'.",
            )

        client_host = request.client.host if request.client else "unknown"
        limit_key = f"{principal.owner_id}:{client_host}"
        allowed, retry_after = rate_limiter.check(limit_key)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded. Retry later.",
                headers={"Retry-After": str(int(retry_after) + 1)},
            )
        return principal

    return _dependency


def verify_session_ownership(session_owner: str | None, principal: Principal) -> None:
    """Raise 403 if an existing session belongs to a different principal."""
    if session_owner is not None and session_owner != principal.owner_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied: session belongs to a different principal.",
        )
