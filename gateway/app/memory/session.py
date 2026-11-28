"""Owner-isolated, SQLite-backed session and opt-in persistent user memory."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from app.config import settings
from app.memory.sanitizer import contains_policy_override, sanitize_memory_text
from app.storage.database import Database, db as default_db


class OwnershipError(PermissionError):
    """Raised when a principal attempts to access a session owned by another principal."""


class MemoryManager:
    """Manages session-scoped history and opt-in persistent user memory with strict ownership checks."""

    def __init__(
        self,
        database: Database | None = None,
        max_session_messages: int | None = None,
        max_context_chars: int | None = None,
        default_ttl_seconds: int | None = None,
        persistent_memory_enabled: bool | None = None,
    ) -> None:
        self._db = database or default_db
        self.max_session_messages = max_session_messages or settings.max_session_messages
        self.max_context_chars = max_context_chars or settings.max_context_chars
        self.default_ttl_seconds = default_ttl_seconds or settings.memory_ttl_seconds
        self.persistent_memory_enabled = (
            persistent_memory_enabled
            if persistent_memory_enabled is not None
            else settings.persistent_memory_enabled
        )

    def ensure_session(
        self,
        owner_id: str,
        session_id: str | None = None,
        title: str = "",
        ttl_seconds: int | None = None,
    ) -> str:
        """Create a new session or verify ownership of an existing session."""
        sid = (session_id or "").strip() or f"sess_{uuid.uuid4().hex[:16]}"
        now = time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        expires_at = now + ttl if ttl and ttl > 0 else None

        with self._db.write_transaction() as conn:
            row = conn.execute(
                "SELECT session_id, owner_id, expires_at FROM sessions WHERE session_id = ?",
                (sid,),
            ).fetchone()
            if row is not None:
                if row["owner_id"] != owner_id:
                    raise OwnershipError("Session belongs to a different principal.")
                # Refresh expiration if expired or active
                if row["expires_at"] is not None and row["expires_at"] <= now:
                    conn.execute("DELETE FROM session_messages WHERE session_id = ?", (sid,))
                conn.execute(
                    "UPDATE sessions SET updated_at = ?, expires_at = ? WHERE session_id = ?",
                    (now, expires_at, sid),
                )
                return sid

            conn.execute(
                """
                INSERT INTO sessions (session_id, owner_id, title, created_at, updated_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sid, owner_id, title[:120], now, now, expires_at),
            )
            return sid

    def get_session(self, owner_id: str, session_id: str) -> dict[str, Any] | None:
        now = time.time()
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            if row["owner_id"] != owner_id:
                raise OwnershipError("Session belongs to a different principal.")
            if row["expires_at"] is not None and row["expires_at"] <= now:
                return None
            return dict(row)

    def list_sessions(self, owner_id: str, limit: int = 50) -> list[dict[str, Any]]:
        now = time.time()
        limit = max(1, min(limit, 200))
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT session_id, owner_id, title, created_at, updated_at, expires_at
                FROM sessions
                WHERE owner_id = ? AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (owner_id, now, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_message(
        self,
        owner_id: str,
        session_id: str,
        role: str,
        content: Any,
        ttl_seconds: int | None = None,
        now: float | None = None,
    ) -> None:
        """Append a message to an owner-verified session and enforce retention limits."""
        self.ensure_session(owner_id=owner_id, session_id=session_id, ttl_seconds=ttl_seconds)
        ts = now if now is not None else time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        expires_at = ts + ttl if ttl and ttl > 0 else None
        serialized = json.dumps(content, ensure_ascii=False, default=str)

        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO session_messages (session_id, owner_id, role, content_json, trusted, created_at, expires_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (session_id, owner_id, role, serialized, ts, expires_at),
            )
            conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
                (ts, session_id),
            )
            # Enforce max message retention cap per session
            conn.execute(
                """
                DELETE FROM session_messages
                WHERE session_id = ?
                  AND id NOT IN (
                      SELECT id FROM session_messages
                      WHERE session_id = ?
                      ORDER BY id DESC
                      LIMIT ?
                  )
                """,
                (session_id, session_id, self.max_session_messages),
            )

    def get_history(
        self,
        owner_id: str,
        session_id: str,
        limit: int | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return non-expired messages for an owner-verified session within context size limits."""
        ts = now if now is not None else time.time()
        cap = limit or self.max_session_messages

        with self._db.connection() as conn:
            sess = conn.execute(
                "SELECT owner_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if sess is None:
                return []
            if sess["owner_id"] != owner_id:
                raise OwnershipError("Session belongs to a different principal.")

            rows = conn.execute(
                """
                SELECT id, role, content_json, trusted, created_at, expires_at
                FROM session_messages
                WHERE session_id = ? AND owner_id = ? AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, owner_id, ts, cap),
            ).fetchall()

        # Trim by character budget (keep newest messages first, then restore chronological order)
        selected: list[dict[str, Any]] = []
        total_chars = 0
        for row in rows:
            raw_json = row["content_json"]
            if total_chars + len(raw_json) > self.max_context_chars and selected:
                break
            total_chars += len(raw_json)
            selected.append(
                {
                    "id": row["id"],
                    "role": row["role"],
                    "content": json.loads(raw_json),
                    "trusted": bool(row["trusted"]),
                    "created_at": row["created_at"],
                }
            )
        selected.reverse()
        return selected

    def clear_session(self, owner_id: str, session_id: str) -> bool:
        """Delete a single owner-verified session and its messages safely."""
        with self._db.write_transaction() as conn:
            sess = conn.execute(
                "SELECT owner_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if sess is None:
                return False
            if sess["owner_id"] != owner_id:
                raise OwnershipError("Session belongs to a different principal.")
            conn.execute("DELETE FROM session_messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            return True

    def clear_owner_memory(self, owner_id: str) -> dict[str, int]:
        """Safely delete all sessions, user memory, and scoped memory belonging ONLY to `owner_id`."""
        with self._db.write_transaction() as conn:
            c1 = conn.execute("DELETE FROM session_messages WHERE owner_id = ?", (owner_id,))
            c2 = conn.execute("DELETE FROM sessions WHERE owner_id = ?", (owner_id,))
            c3 = conn.execute("DELETE FROM user_memory WHERE owner_id = ?", (owner_id,))
            c4 = conn.execute("DELETE FROM scoped_memory WHERE owner_id = ?", (owner_id,))
            return {
                "messages_deleted": c1.rowcount,
                "sessions_deleted": c2.rowcount,
                "user_memory_deleted": c3.rowcount,
                "scoped_memory_deleted": c4.rowcount,
            }

    # --- Opt-in Persistent User Memory (untrusted data only) ---

    def save_user_memory(
        self,
        owner_id: str,
        key: str,
        value: str,
        source: str = "user",
        ttl_seconds: int | None = None,
        force_enable: bool = False,
    ) -> dict[str, Any]:
        if not (self.persistent_memory_enabled or force_enable):
            raise RuntimeError("Persistent user memory is disabled by configuration.")
        clean_key = key.strip()[:100]
        raw_value = value.strip()[:2000]
        if not clean_key:
            raise ValueError("Memory key cannot be empty.")
        if contains_policy_override(raw_value):
            self._db.record_audit(
                event_type="memory_policy_override_rejected",
                outcome="rejected",
                owner_id=owner_id,
                resource=f"user_memory/{clean_key}",
            )
            raise ValueError("Memory value rejected: contains policy-override directives.")

        clean_value, redacted_kinds = sanitize_memory_text(raw_value)
        now = time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        expires_at = now + ttl if ttl and ttl > 0 else None

        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO user_memory (owner_id, memory_key, memory_value, source, trusted, created_at, expires_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(owner_id, memory_key) DO UPDATE SET
                    memory_value = excluded.memory_value,
                    source = excluded.source,
                    trusted = 0,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (owner_id, clean_key, clean_value, source, now, expires_at),
            )
        if redacted_kinds:
            self._db.record_audit(
                event_type="memory_secret_redacted",
                outcome="redacted",
                owner_id=owner_id,
                resource=f"user_memory/{clean_key}",
                details={"redacted_kinds": redacted_kinds},
            )
        return {
            "owner_id": owner_id,
            "key": clean_key,
            "value": clean_value,
            "trusted": False,
            "expires_at": expires_at,
            "secrets_redacted": redacted_kinds,
        }

    def get_user_memory(self, owner_id: str, now: float | None = None) -> list[dict[str, Any]]:
        if not self.persistent_memory_enabled:
            return []
        ts = now if now is not None else time.time()
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT memory_key, memory_value, source, trusted, created_at, expires_at
                FROM user_memory
                WHERE owner_id = ? AND (expires_at IS NULL OR expires_at > ?)
                ORDER BY created_at DESC
                LIMIT 50
                """,
                (owner_id, ts),
            ).fetchall()
        return [
            {
                "key": r["memory_key"],
                "value": r["memory_value"],
                "source": r["source"],
                "trusted": False,  # Always untrusted informational data
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_user_memory_key(self, owner_id: str, key: str) -> bool:
        with self._db.connection() as conn:
            cur = conn.execute(
                "DELETE FROM user_memory WHERE owner_id = ? AND memory_key = ?",
                (owner_id, key),
            )
            return cur.rowcount > 0


memory_manager = MemoryManager()
