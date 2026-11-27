"""TaskFlow — Working Local Task Manager with PBKDF2 Auth, SQLite Persistence, and Owner-Isolated CRUD."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any


class AuthError(PermissionError):
    """Raised when credentials or session token are invalid."""


class NotFoundError(KeyError):
    """Raised when a task does not exist or is not owned by the caller."""


class TaskManagerService:
    """Self-contained SQLite-backed task manager with user authentication and CRUD."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    salt TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'todo',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (owner_id) REFERENCES users(id) ON DELETE CASCADE
                );
                """
            )

    @staticmethod
    def _hash_password(password: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000).hex()

    @staticmethod
    def _hash_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def register_user(self, username: str, password: str) -> dict[str, Any]:
        clean_user = username.strip()
        if len(clean_user) < 2 or len(password) < 6:
            raise ValueError("Username must be >=2 chars and password >=6 chars.")
        salt = secrets.token_hex(16)
        pw_hash = self._hash_password(password, salt)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO users (username, salt, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (clean_user, salt, pw_hash, time.time()),
            )
            return {"id": cur.lastrowid, "username": clean_user}

    def login(self, username: str, password: str) -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM users WHERE username = ?", (username.strip(),)).fetchone()
            if row is None:
                raise AuthError("Invalid username or password.")
            expected = self._hash_password(password, row["salt"])
            if not hmac.compare_digest(expected, row["password_hash"]):
                raise AuthError("Invalid username or password.")
            raw_token = secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO tokens (token_hash, user_id, created_at) VALUES (?, ?, ?)",
                (self._hash_token(raw_token), row["id"], time.time()),
            )
            return raw_token

    def authenticate(self, token: str | None) -> dict[str, Any]:
        if not token or not token.strip():
            raise AuthError("Missing authentication token.")
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT u.id, u.username FROM tokens t
                JOIN users u ON u.id = t.user_id
                WHERE t.token_hash = ?
                """,
                (self._hash_token(token.strip()),),
            ).fetchone()
        if row is None:
            raise AuthError("Invalid authentication token.")
        return {"id": row["id"], "username": row["username"]}

    def create_task(self, token: str, title: str, description: str = "") -> dict[str, Any]:
        user = self.authenticate(token)
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Task title cannot be empty.")
        now = time.time()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO tasks (owner_id, title, description, status, created_at, updated_at) VALUES (?, ?, ?, 'todo', ?, ?)",
                (user["id"], clean_title, description.strip(), now, now),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def list_tasks(self, token: str) -> list[dict[str, Any]]:
        user = self.authenticate(token)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE owner_id = ? ORDER BY id ASC", (user["id"],)
            ).fetchall()
        return [dict(r) for r in rows]

    def update_task(self, token: str, task_id: int, *, title: str | None = None, status: str | None = None) -> dict[str, Any]:
        user = self.authenticate(token)
        if status is not None and status not in {"todo", "in_progress", "done"}:
            raise ValueError("Invalid task status.")
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT * FROM tasks WHERE id = ? AND owner_id = ?", (task_id, user["id"])
            ).fetchone()
            if existing is None:
                raise NotFoundError("Task not found.")
            new_title = title.strip() if title is not None else existing["title"]
            new_status = status if status is not None else existing["status"]
            conn.execute(
                "UPDATE tasks SET title = ?, status = ?, updated_at = ? WHERE id = ? AND owner_id = ?",
                (new_title, new_status, time.time(), task_id, user["id"]),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row)

    def delete_task(self, token: str, task_id: int) -> bool:
        user = self.authenticate(token)
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM tasks WHERE id = ? AND owner_id = ?", (task_id, user['id']))
            if cur.rowcount == 0:
                raise NotFoundError("Task not found.")
        return True
