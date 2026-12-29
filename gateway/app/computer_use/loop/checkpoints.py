"""Owner-isolated SQLite CheckpointStore for pause/resume/cancel of closed-loop computer-use tasks."""

from __future__ import annotations

import json
import time
from typing import Any

from app.computer_use.schemas import LoopCheckpoint
from app.storage.database import Database, db as default_db


class CheckpointStore:
    """Persists and restores closed-loop computer-use checkpoints with strict owner isolation."""

    def __init__(self, *, database: Database | None = None) -> None:
        self._db = database or default_db
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS computer_use_checkpoints (
                    owner_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (owner_id, task_id)
                )
                """
            )

    def save(self, checkpoint: LoopCheckpoint) -> LoopCheckpoint:
        checkpoint.updated_at = time.time()
        blob = json.dumps(checkpoint.to_dict(), ensure_ascii=False, default=str)
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO computer_use_checkpoints (owner_id, task_id, state, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(owner_id, task_id) DO UPDATE SET
                    state = excluded.state,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (checkpoint.owner_id, checkpoint.task_id, checkpoint.state, blob, checkpoint.updated_at),
            )
        return checkpoint

    def load(self, owner_id: str, task_id: str) -> LoopCheckpoint | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM computer_use_checkpoints WHERE owner_id = ? AND task_id = ?",
                (owner_id, task_id),
            ).fetchone()
        if row is None:
            return None
        data = json.loads(str(row["payload_json"]))
        return LoopCheckpoint(
            checkpoint_id=str(data["checkpoint_id"]),
            task_id=str(data["task_id"]),
            owner_id=str(data["owner_id"]),
            objective=str(data["objective"]),
            state=str(data["state"]),
            current_step_index=int(data["current_step_index"]),
            completed_steps=list(data.get("completed_steps") or []),
            pending_steps=list(data.get("pending_steps") or []),
            active_app=data.get("active_app"),
            browser_url=data.get("browser_url"),
            error_history=list(data.get("error_history") or []),
            recovery_history=list(data.get("recovery_history") or []),
            cost_units_used=float(data.get("cost_units_used") or 0.0),
            max_cost_units=float(data.get("max_cost_units") or 100.0),
            max_steps=int(data.get("max_steps") or 25),
            elapsed_seconds=float(data.get("elapsed_seconds") or 0.0),
            total_timeout_seconds=float(data.get("total_timeout_seconds") or 300.0),
            context_data=dict(data.get("context_data") or {}),
            updated_at=float(data.get("updated_at") or time.time()),
        )

    def list_for_owner(self, owner_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM computer_use_checkpoints WHERE owner_id = ? ORDER BY updated_at DESC LIMIT ?",
                (owner_id, max(1, min(int(limit), 100))),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(json.loads(str(r["payload_json"])))
            except Exception:
                continue
        return out
