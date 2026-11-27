"""Owner-isolated Project, Preference, Task, and Long-Term Memory with Hybrid Lexical Retrieval.

HONEST RETRIEVAL DISCLOSURE:
- This store uses lexical BM25 + character 3-gram cosine similarity (NOT neural embeddings
  or a vector database). It is intentionally designed for 16 GB RAM Windows workstations so
  it adds ~0 MB RAM overhead while supporting English and Arabic lexical retrieval.
- All retrieved memories are strictly untrusted informational data (`trusted: False`).
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid
from collections import Counter
from typing import Any, Literal

from app.config import settings
from app.routing.intent_engine import normalize_text
from app.storage.database import Database, db as default_db

MemoryNamespace = Literal["project", "preference", "task", "long_term"]
VALID_NAMESPACES = {"project", "preference", "task", "long_term"}

_TOKEN_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]+")


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(normalize_text(text))


def _char_ngrams(text: str, n: int = 3) -> Counter[str]:
    norm = normalize_text(text).replace(" ", "_")
    if len(norm) < n:
        return Counter([norm]) if norm else Counter()
    return Counter(norm[i : i + n] for i in range(len(norm) - n + 1))


def _cosine_sim(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    return dot / (norm_a * norm_b) if norm_a and norm_b else 0.0


class SemanticMemoryStore:
    """Owner-isolated structured long-term memory with hybrid BM25 + char n-gram retrieval."""

    def __init__(
        self,
        database: Database | None = None,
        *,
        enabled: bool | None = None,
        default_ttl_seconds: int | None = None,
    ) -> None:
        self._db = database or default_db
        self._enabled_override = enabled
        self.default_ttl_seconds = default_ttl_seconds or settings.memory_ttl_seconds

    @property
    def is_enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return settings.persistent_memory_enabled

    def upsert(
        self,
        *,
        owner_id: str,
        namespace: MemoryNamespace,
        key: str,
        content: str,
        scope_id: str = "default",
        tags: list[str] | None = None,
        ttl_seconds: int | None = None,
        force_enable: bool = False,
        source_agent_id: str | None = None,
        source_task_id: str | None = None,
    ) -> dict[str, Any]:
        if not (self.is_enabled or force_enable):
            raise RuntimeError("Persistent memory is disabled. Enable AI_OS_PERSISTENT_MEMORY_ENABLED=true.")
        if namespace not in VALID_NAMESPACES:
            raise ValueError(f"Invalid memory namespace '{namespace}'. Allowed: {sorted(VALID_NAMESPACES)}")

        clean_key = key.strip()[:120]
        clean_scope = (scope_id or "default").strip()[:120]
        clean_content = content.strip()[:4000]
        if not clean_key or not clean_content:
            raise ValueError("Memory key and content must be non-empty.")

        now = time.time()
        ttl = ttl_seconds if ttl_seconds is not None else self.default_ttl_seconds
        expires_at = now + ttl if ttl and ttl > 0 else None
        mem_id = f"mem_{uuid.uuid4().hex[:14]}"
        clean_tags = [str(t).strip()[:40] for t in (tags or []) if str(t).strip()][:12]

        conflict_detected = False
        previous_preview = ""
        with self._db.connection() as conn:
            existing = conn.execute(
                """
                SELECT memory_id, content, version FROM scoped_memory
                WHERE owner_id = ? AND namespace = ? AND scope_id = ? AND memory_key = ?
                """,
                (owner_id, namespace, clean_scope, clean_key),
            ).fetchone()
            if existing is not None and existing["content"] != clean_content:
                conflict_detected = True
                previous_preview = str(existing["content"])[:160]

            conn.execute(
                """
                INSERT INTO scoped_memory (
                    memory_id, owner_id, namespace, scope_id, memory_key, content,
                    tags_json, trusted, source_agent_id, source_task_id, version,
                    created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(owner_id, namespace, scope_id, memory_key) DO UPDATE SET
                    content = excluded.content,
                    tags_json = excluded.tags_json,
                    trusted = 0,
                    source_agent_id = COALESCE(excluded.source_agent_id, scoped_memory.source_agent_id),
                    source_task_id = COALESCE(excluded.source_task_id, scoped_memory.source_task_id),
                    version = COALESCE(scoped_memory.version, 1) + 1,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (
                    mem_id,
                    owner_id,
                    namespace,
                    clean_scope,
                    clean_key,
                    clean_content,
                    json.dumps(clean_tags, ensure_ascii=False),
                    source_agent_id,
                    source_task_id,
                    now,
                    now,
                    expires_at,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM scoped_memory
                WHERE owner_id = ? AND namespace = ? AND scope_id = ? AND memory_key = ?
                """,
                (owner_id, namespace, clean_scope, clean_key),
            ).fetchone()

        item = self._row_to_item(row)
        item["conflict_updated"] = conflict_detected
        if conflict_detected:
            self._db.record_audit(
                event_type="memory_conflict_updated",
                outcome="version_incremented",
                owner_id=owner_id,
                resource=f"{namespace}/{clean_scope}/{clean_key}",
                details={
                    "version": item["version"],
                    "source_agent_id": source_agent_id,
                    "previous_preview": previous_preview,
                },
            )
        return item

    def list_items(
        self,
        owner_id: str,
        *,
        namespace: str | None = None,
        scope_id: str | None = None,
        limit: int = 100,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = now if now is not None else time.time()
        limit = max(1, min(limit, 200))
        clauses = ["owner_id = ?", "(expires_at IS NULL OR expires_at > ?)"]
        params: list[Any] = [owner_id, ts]
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace)
        if scope_id:
            clauses.append("scope_id = ?")
            params.append(scope_id)
        params.append(limit)
        query = f"SELECT * FROM scoped_memory WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?"
        with self._db.connection() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [self._row_to_item(r) for r in rows]

    def delete_item(self, owner_id: str, memory_id: str) -> bool:
        with self._db.connection() as conn:
            cur = conn.execute(
                "DELETE FROM scoped_memory WHERE memory_id = ? AND owner_id = ?",
                (memory_id, owner_id),
            )
            return cur.rowcount > 0

    def search(
        self,
        *,
        owner_id: str,
        query: str,
        namespace: str | None = None,
        scope_id: str | None = None,
        top_k: int = 5,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid BM25 + character-3-gram cosine retrieval strictly scoped to `owner_id`."""
        q_tokens = _tokenize(query)
        q_ngrams = _char_ngrams(query)
        if not q_tokens and not q_ngrams:
            return []

        docs = self.list_items(owner_id, namespace=namespace, scope_id=scope_id, limit=200, now=now)
        if not docs:
            return []

        # Build corpus token statistics for BM25
        doc_tokens = [
            _tokenize(f"{d['key']} {d['content']} {' '.join(d['tags'])}")
            for d in docs
        ]
        n_docs = len(docs)
        avgdl = sum(len(t) for t in doc_tokens) / max(1, n_docs)
        df: Counter[str] = Counter()
        for toks in doc_tokens:
            for tok in set(toks):
                df[tok] += 1

        k1, b = 1.5, 0.75
        scored: list[tuple[float, dict[str, Any]]] = []

        for doc, toks in zip(docs, doc_tokens):
            tf = Counter(toks)
            dl = len(toks)
            bm25 = 0.0
            for qt in q_tokens:
                if qt not in tf:
                    continue
                idf = math.log(1.0 + (n_docs - df[qt] + 0.5) / (df[qt] + 0.5))
                denom = tf[qt] + k1 * (1.0 - b + b * (dl / max(1.0, avgdl)))
                bm25 += idf * ((tf[qt] * (k1 + 1.0)) / max(1e-6, denom))

            doc_text = f"{doc['key']} {doc['content']} {' '.join(doc['tags'])}"
            ngram_score = _cosine_sim(q_ngrams, _char_ngrams(doc_text))
            combined = round(bm25 + 1.5 * ngram_score, 4)
            if combined > 0.05:
                enriched = dict(doc)
                enriched["score"] = combined
                enriched["retrieval_method"] = "lexical_bm25_char_ngram"
                enriched["trusted"] = False
                scored.append((combined, enriched))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[: max(1, min(top_k, 25))]]

    @staticmethod
    def _row_to_item(row) -> dict[str, Any]:
        return {
            "memory_id": row["memory_id"],
            "owner_id": row["owner_id"],
            "namespace": row["namespace"],
            "scope_id": row["scope_id"],
            "key": row["memory_key"],
            "content": row["content"],
            "tags": json.loads(row["tags_json"] or "[]"),
            "trusted": False,
            "source_agent_id": row["source_agent_id"] if "source_agent_id" in row.keys() else None,
            "source_task_id": row["source_task_id"] if "source_task_id" in row.keys() else None,
            "version": int(row["version"]) if "version" in row.keys() and row["version"] is not None else 1,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "expires_at": row["expires_at"],
        }


semantic_memory = SemanticMemoryStore()
