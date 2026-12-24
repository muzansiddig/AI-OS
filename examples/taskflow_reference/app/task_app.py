"""TaskFlow Core Domain Service — PBKDF2 Auth, Token Revocation, Owner-Isolated CRUD, and Filtering."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from app.database import TaskDatabase

VALID_STATUSES = {"todo", "in_progress", "done"}
VALID_PRIORITIES = {"low", "medium", "high"}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AuthError(PermissionError):
    """Raised when credentials or session token are missing, invalid, or revoked."""


class ConflictError(ValueError):
    """Raised when registering a username that already exists."""


class ValidationError(ValueError):
    """Raised when user or task inputs violate business constraints."""


class NotFoundError(KeyError):
    """Raised when a task does not exist or belongs to another owner."""


class TaskManagerService:
    """Thread-safe, SQLite-backed task management service with strict owner isolation."""

    def __init__(self, db_path: str | Path) -> None:
        self.db = TaskDatabase(db_path)

    @staticmethod
    def _hash_password(password: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000).hex()

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def register_user(self, username: str, password: str) -> dict[str, Any]:
        clean_user = (username or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", clean_user):
            raise ValidationError("Username must be 3-32 alphanumeric/._- characters.")
        if not password or len(password) < 8:
            raise ValidationError("Password must be at least 8 characters.")
        salt = secrets.token_hex(16)
        pw_hash = self._hash_password(password, salt)
        try:
            with self.db.connection() as conn:
                cur = conn.execute(
                    "INSERT INTO users (username, salt, password_hash, created_at) VALUES (?, ?, ?, ?)",
                    (clean_user, salt, pw_hash, time.time()),
                )
                return {"id": int(cur.lastrowid), "username": clean_user}
        except sqlite3.IntegrityError as exc:
            raise ConflictError(f"Username '{clean_user}' is already registered.") from exc

    def login(self, username: str, password: str) -> str:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT id, username, salt, password_hash FROM users WHERE username = ?",
                ((username or "").strip(),),
            ).fetchone()
            if row is None:
                raise AuthError("Invalid username or password.")
            expected = self._hash_password(password or "", row["salt"])
            if not hmac.compare_digest(expected, row["password_hash"]):
                raise AuthError("Invalid username or password.")
            raw_token = secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO tokens (token_hash, user_id, revoked, created_at) VALUES (?, ?, 0, ?)",
                (self._hash_token(raw_token), row["id"], time.time()),
            )
            return raw_token

    def logout(self, token: str) -> bool:
        user = self.authenticate(token)
        with self.db.connection() as conn:
            cur = conn.execute(
                "UPDATE tokens SET revoked = 1 WHERE token_hash = ? AND user_id = ?",
                (self._hash_token(token.strip()), user["id"]),
            )
            return cur.rowcount > 0

    def authenticate(self, token: str | None) -> dict[str, Any]:
        if not token or not isinstance(token, str) or not token.strip():
            raise AuthError("Authentication token is required.")
        tok_hash = self._hash_token(token.strip())
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.username, t.revoked
                FROM tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = ?
                """,
                (tok_hash,),
            ).fetchone()
        if row is None or int(row["revoked"]) != 0:
            raise AuthError("Invalid or revoked authentication token.")
        return {"id": int(row["id"]), "username": row["username"]}

    def create_task(
        self,
        token: str,
        title: str,
        description: str = "",
        *,
        priority: str = "medium",
        due_date: str | None = None,
    ) -> dict[str, Any]:
        user = self.authenticate(token)
        clean_title = (title or "").strip()
        if not clean_title or len(clean_title) > 200:
            raise ValidationError("Task title must be 1-200 characters.")
        if priority not in VALID_PRIORITIES:
            raise ValidationError(f"Priority must be one of {sorted(VALID_PRIORITIES)}.")
        clean_due = due_date.strip() if isinstance(due_date, str) and due_date.strip() else None
        if clean_due and not _DATE_RE.fullmatch(clean_due):
            raise ValidationError("due_date must match YYYY-MM-DD.")
        now = time.time()
        with self.db.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (owner_id, title, description, status, priority, due_date, created_at, updated_at)
                VALUES (?, ?, ?, 'todo', ?, ?, ?, ?)
                """,
                (user["id"], clean_title, (description or "").strip()[:2000], priority, clean_due, now, now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_tasks(
        self,
        token: str,
        *,
        status: str | None = None,
        priority: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        user = self.authenticate(token)
        clauses = ["owner_id = ?"]
        params: list[Any] = [user["id"]]
        if status:
            if status not in VALID_STATUSES:
                raise ValidationError(f"Invalid status filter '{status}'.")
            clauses.append("status = ?")
            params.append(status)
        if priority:
            if priority not in VALID_PRIORITIES:
                raise ValidationError(f"Invalid priority filter '{priority}'.")
            clauses.append("priority = ?")
            params.append(priority)
        if search and search.strip():
            clauses.append("(title LIKE ? OR description LIKE ?)")
            term = f"%{search.strip()}%"
            params.extend([term, term])

        query = f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC, id DESC"
        with self.db.connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def get_task(self, token: str, task_id: int) -> dict[str, Any]:
        user = self.authenticate(token)
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND owner_id = ?", (task_id, user["id"])
            ).fetchone()
        if row is None:
            raise NotFoundError("Task not found.")
        return dict(row)

    def update_task(
        self,
        token: str,
        task_id: int,
        *,
        title: str | None = None,
        description: str | None = None,
        status: str | None = None,
        priority: str | None = None,
        due_date: str | None = None,
    ) -> dict[str, Any]:
        user = self.authenticate(token)
        if status is not None and status not in VALID_STATUSES:
            raise ValidationError(f"Status must be one of {sorted(VALID_STATUSES)}.")
        if priority is not None and priority not in VALID_PRIORITIES:
            raise ValidationError(f"Priority must be one of {sorted(VALID_PRIORITIES)}.")
        if title is not None and (not title.strip() or len(title.strip()) > 200):
            raise ValidationError("Task title must be 1-200 characters.")
        if due_date is not None and due_date.strip() and not _DATE_RE.fullmatch(due_date.strip()):
            raise ValidationError("due_date must match YYYY-MM-DD.")

        with self.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND owner_id = ?", (task_id, user["id"])
            ).fetchone()
            if existing is None:
                raise NotFoundError("Task not found.")
            new_title = title.strip() if title is not None else existing["title"]
            new_desc = description.strip()[:2000] if description is not None else existing["description"]
            new_status = status if status is not None else existing["status"]
            new_priority = priority if priority is not None else existing["priority"]
            new_due = (due_date.strip() or None) if due_date is not None else existing["due_date"]
            conn.execute(
                """
                UPDATE tasks
                SET title = ?, description = ?, status = ?, priority = ?, due_date = ?, updated_at = ?
                WHERE id = ? AND owner_id = ?
                """,
                (new_title, new_desc, new_status, new_priority, new_due, time.time(), task_id, user["id"]),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row)

    def delete_task(self, token: str, task_id: int) -> bool:
        user = self.authenticate(token)
        with self.db.connection() as conn:
            cur = conn.execute("DELETE FROM tasks WHERE id = ? AND owner_id = ?", (task_id, user["id"]))
            if cur.rowcount == 0:
                raise NotFoundError("Task not found.")
        return True

    def get_summary(self, token: str) -> dict[str, int]:
        user = self.authenticate(token)
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM tasks WHERE owner_id = ? GROUP BY status",
                (user["id"],),
            ).fetchall()
        counts = {"total": 0, "todo": 0, "in_progress": 0, "done": 0}
        for r in rows:
            counts[r["status"]] = int(r["cnt"])
            counts["total"] += int(r["cnt"])
        return counts
