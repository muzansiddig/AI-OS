"""Owner- and task-scoped artifact registry backed by SQLite."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from app.storage.database import Database, db as default_db


class ArtifactManager:
    """Stores and retrieves artifact metadata strictly scoped by owner, session, and task."""

    def __init__(self, database: Database | None = None) -> None:
        self._db = database or default_db

    def register(
        self,
        owner_id: str,
        path: Path | str,
        session_id: str | None = None,
        task_id: str | None = None,
        media_type: str = "text/plain",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        target = Path(path).resolve()
        if not target.exists() or not target.is_file():
            return None

        artifact_id = f"art_{uuid.uuid4().hex[:16]}"
        size_bytes = target.stat().st_size
        now = time.time()
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, owner_id, session_id, task_id, name, path,
                    media_type, size_bytes, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    owner_id,
                    session_id,
                    task_id,
                    target.name,
                    str(target),
                    media_type,
                    size_bytes,
                    json.dumps(metadata or {}, ensure_ascii=False, default=str),
                    now,
                ),
            )
        return {
            "artifact_id": artifact_id,
            "owner_id": owner_id,
            "session_id": session_id,
            "task_id": task_id,
            "name": target.name,
            "path": str(target),
            "media_type": media_type,
            "size_bytes": size_bytes,
            "metadata": metadata or {},
            "created_at": now,
        }

    def list_for_owner(
        self,
        owner_id: str,
        session_id: str | None = None,
        task_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        params.append(limit)

        query = f"""
            SELECT artifact_id, owner_id, session_id, task_id, name, path,
                   media_type, size_bytes, metadata_json, created_at
            FROM artifacts
            WHERE {' AND '.join(clauses)}
            ORDER BY created_at DESC
            LIMIT ?
        """
        with self._db.connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()

        return [
            {
                "artifact_id": r["artifact_id"],
                "owner_id": r["owner_id"],
                "session_id": r["session_id"],
                "task_id": r["task_id"],
                "name": r["name"],
                "path": r["path"],
                "media_type": r["media_type"],
                "size_bytes": r["size_bytes"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def delete_for_owner(self, owner_id: str, artifact_id: str) -> bool:
        with self._db.connection() as conn:
            cur = conn.execute(
                "DELETE FROM artifacts WHERE artifact_id = ? AND owner_id = ?",
                (artifact_id, owner_id),
            )
            return cur.rowcount > 0


artifacts = ArtifactManager()
