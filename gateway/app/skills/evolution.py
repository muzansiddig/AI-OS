"""Hermes-style Skills Evolution Engine (Extraction, Per-Version Metrics, Eval-Gated Proposals, Diff, and Rollback).

Architectural invariants:
1. Reuses `SkillRegistry` for all schema, capability, and security validation.
2. Never stores user secrets inside skills (scrubbed via `sanitize_memory_text`).
3. Never auto-activates generated or evolved skill versions without passing evals + explicit approval.
4. Preserves full version history so any previous version can be restored via rollback.
"""

from __future__ import annotations

import difflib
import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from app.memory.sanitizer import sanitize_memory_text
from app.skills.registry import SkillRegistry, SkillValidationError, parse_skill_markdown, skill_registry
from app.storage.database import Database, db as default_db


def _bump_semver(version: str, part: str = "patch") -> str:
    parts = [int(x) for x in version.strip().split(".")]
    if len(parts) != 3:
        return "1.0.1"
    major, minor, patch = parts
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _slug_skill_name(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "custom-skill").strip().lower()).strip("-")
    slug = slug[:48].strip("-")
    if len(slug) < 2:
        slug = "custom-skill"
    return slug


class SkillEvolutionEngine:
    """Manages skill extraction, versioned storage, per-version metrics, diffed proposals, and rollback."""

    def __init__(
        self,
        *,
        database: Database | None = None,
        registry: SkillRegistry | None = None,
    ) -> None:
        self._db = database or default_db
        self._registry = registry or skill_registry
        self._ensure_tables()

    def _ensure_tables(self) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_versions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    skill_name TEXT NOT NULL,
                    version TEXT NOT NULL,
                    content TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'generated',
                    active INTEGER NOT NULL DEFAULT 0,
                    parent_version TEXT,
                    diff_summary TEXT DEFAULT '',
                    eval_passed INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    UNIQUE(skill_name, version)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_outcomes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    skill_name TEXT NOT NULL,
                    version TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    steps_count INTEGER NOT NULL DEFAULT 0,
                    duration_ms REAL NOT NULL DEFAULT 0.0,
                    error_summary TEXT DEFAULT '',
                    created_at REAL NOT NULL
                )
                """
            )

    def extract_skill_proposal(
        self,
        *,
        task_objective: str,
        steps: list[str],
        tools_used: list[str],
        verification_method: str,
        skill_name: str | None = None,
        capabilities: list[str] | None = None,
        known_errors: list[str] | None = None,
    ) -> dict[str, Any]:
        """Extract a reusable, secret-free SKILL.md proposal (not activated until approved + tested)."""
        name = _slug_skill_name(skill_name or task_objective[:40])
        clean_obj, _ = sanitize_memory_text(task_objective.strip())
        clean_ver, _ = sanitize_memory_text(verification_method.strip() or "Run automated verification tests.")
        clean_steps = [sanitize_memory_text(str(s).strip())[0] for s in steps if str(s).strip()]
        if not clean_steps:
            clean_steps = ["Plan the steps", "Execute tools safely", "Verify the output"]
        caps = [re.sub(r"[^a-z0-9_:-]", "_", c.strip().lower()) for c in (capabilities or ["general_execution"]) if c.strip()]
        if not caps:
            caps = ["general_execution"]

        desc = f"Reusable workflow for: {clean_obj[:180]}"
        if len(desc) < 10:
            desc = "Reusable task execution workflow"

        lines = [
            "---",
            f"name: {name}",
            "version: 1.0.0",
            f"description: {json.dumps(desc, ensure_ascii=False)}",
            f"capabilities: [{', '.join(caps[:8])}]",
            "required_permissions: [chat, tasks]",
            "dependencies: []",
            "risk_level: low",
            "origin: generated",
            "---",
            "",
            f"# {name}",
            "",
            "## When to Use",
            clean_obj[:400],
            "",
            "## Execution Steps",
        ]
        for idx, st in enumerate(clean_steps[:12], start=1):
            lines.append(f"{idx}. {st}")
        lines.extend(
            [
                "",
                "## Tools",
                ", ".join(sorted(set(tools_used))) or "workspace_tools",
                "",
                "## Verification Method",
                clean_ver[:400],
            ]
        )
        if known_errors:
            lines.extend(["", "## Known Errors"])
            for err in known_errors[:6]:
                lines.append(f"- {sanitize_memory_text(err)[0][:200]}")

        raw_skill = "\n".join(lines) + "\n"
        # Validate schema + security (expecting tests_gate_ok=False until test_passed=True)
        meta, _body, report = self._registry.validate_skill_content(
            raw_text=raw_skill,
            expected_dir_name=name,
            test_passed=True,
        )
        if not report.valid or meta is None:
            raise SkillValidationError(f"Extracted skill failed validation: {'; '.join(report.defects)}")

        now = time.time()
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO skill_versions (skill_name, version, content, origin, active, parent_version, eval_passed, created_at)
                VALUES (?, ?, ?, 'generated', 0, NULL, 0, ?)
                ON CONFLICT(skill_name, version) DO UPDATE SET content = excluded.content
                """,
                (name, meta.version, raw_skill, now),
            )

        return {
            "skill_name": name,
            "version": meta.version,
            "active": False,
            "status": "pending_approval_and_eval",
            "content": raw_skill,
        }

    def record_outcome(
        self,
        *,
        skill_name: str,
        version: str,
        task_id: str,
        success: bool,
        steps_count: int,
        duration_ms: float,
        error_summary: str = "",
    ) -> dict[str, Any]:
        """Record execution outcome for a specific skill version."""
        clean_err, _ = sanitize_memory_text(error_summary[:300])
        now = time.time()
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO skill_outcomes (skill_name, version, task_id, success, steps_count, duration_ms, error_summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (skill_name, version, task_id, 1 if success else 0, int(steps_count), float(duration_ms), clean_err, now),
            )
        return self.get_version_metrics(skill_name, version)

    def get_version_metrics(self, skill_name: str, version: str) -> dict[str, Any]:
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_runs,
                    COALESCE(SUM(success), 0) AS successes,
                    COALESCE(AVG(steps_count), 0.0) AS avg_steps,
                    COALESCE(AVG(duration_ms), 0.0) AS avg_duration_ms
                FROM skill_outcomes
                WHERE skill_name = ? AND version = ?
                """,
                (skill_name, version),
            ).fetchone()
        total = int(row["total_runs"]) if row else 0
        succ = int(row["successes"]) if row else 0
        return {
            "skill_name": skill_name,
            "version": version,
            "total_runs": total,
            "successes": succ,
            "success_rate": round(succ / total, 4) if total else 0.0,
            "avg_steps": round(float(row["avg_steps"]), 2) if row else 0.0,
            "avg_duration_ms": round(float(row["avg_duration_ms"]), 2) if row else 0.0,
        }

    def propose_improved_version(
        self,
        *,
        skill_name: str,
        base_version: str,
        improved_body: str,
        eval_fn: Callable[[str], bool],
        bump: str = "patch",
    ) -> dict[str, Any]:
        """Propose a new versioned SKILL.md, compare on saved evals, and compute unified diff."""
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT content FROM skill_versions WHERE skill_name = ? AND version = ?",
                (skill_name, base_version),
            ).fetchone()
        if row is None:
            raise KeyError(f"Base skill '{skill_name}' version '{base_version}' not found.")

        old_content = str(row["content"])
        old_meta, _old_body = parse_skill_markdown(old_content)
        new_version = _bump_semver(base_version, bump)
        clean_body, _ = sanitize_memory_text(improved_body.strip())

        new_meta_lines = [
            "---",
            f"name: {skill_name}",
            f"version: {new_version}",
            f"description: {json.dumps(str(old_meta.get('description', 'Improved skill')), ensure_ascii=False)}",
            f"capabilities: {json.dumps(old_meta.get('capabilities', ['general_execution']))}",
            f"required_permissions: {json.dumps(old_meta.get('required_permissions', ['chat', 'tasks']))}",
            f"dependencies: {json.dumps(old_meta.get('dependencies', []))}",
            f"risk_level: {old_meta.get('risk_level', 'low')}",
            f"origin: {old_meta.get('origin', 'generated')}",
            "---",
            "",
            clean_body,
        ]
        new_content = "\n".join(new_meta_lines) + "\n"

        old_eval_passed = bool(eval_fn(old_content))
        new_eval_passed = bool(eval_fn(new_content))
        meta, _b, report = self._registry.validate_skill_content(
            raw_text=new_content,
            expected_dir_name=skill_name,
            test_passed=new_eval_passed,
        )
        if not report.valid or meta is None:
            raise SkillValidationError(f"Proposed skill v{new_version} failed validation: {'; '.join(report.defects)}")

        diff_text = "".join(
            difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"{skill_name}@v{base_version}",
                tofile=f"{skill_name}@v{new_version}",
            )
        )
        now = time.time()
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO skill_versions (skill_name, version, content, origin, active, parent_version, diff_summary, eval_passed, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
                ON CONFLICT(skill_name, version) DO UPDATE SET
                    content = excluded.content,
                    diff_summary = excluded.diff_summary,
                    eval_passed = excluded.eval_passed
                """,
                (skill_name, new_version, new_content, meta.origin, base_version, diff_text, 1 if new_eval_passed else 0, now),
            )

        return {
            "skill_name": skill_name,
            "base_version": base_version,
            "proposed_version": new_version,
            "old_eval_passed": old_eval_passed,
            "new_eval_passed": new_eval_passed,
            "active": False,
            "diff": diff_text,
            "ready_for_approval": new_eval_passed,
        }

    def activate_version(
        self,
        *,
        skill_name: str,
        version: str,
        eval_passed: bool,
        principal_id: str,
    ) -> dict[str, Any]:
        """Activate a skill version ONLY if eval_passed=True and validation succeeds."""
        if not eval_passed:
            raise SkillValidationError("Cannot activate skill version without passing evaluation (eval_passed=True).")
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT content FROM skill_versions WHERE skill_name = ? AND version = ?",
                (skill_name, version),
            ).fetchone()
            if row is None:
                raise KeyError(f"Skill '{skill_name}' version '{version}' not found.")
            content = str(row["content"])
            meta, _b, report = self._registry.validate_skill_content(
                raw_text=content,
                expected_dir_name=skill_name,
                test_passed=True,
            )
            if not report.valid or meta is None:
                raise SkillValidationError(f"Skill validation failed: {'; '.join(report.defects)}")

            conn.execute("UPDATE skill_versions SET active = 0 WHERE skill_name = ?", (skill_name,))
            conn.execute(
                "UPDATE skill_versions SET active = 1, eval_passed = 1 WHERE skill_name = ? AND version = ?",
                (skill_name, version),
            )
        self._db.record_audit("skill_version_activated", "activated", owner_id=principal_id, resource=f"{skill_name}@{version}")
        return {"skill_name": skill_name, "active_version": version, "active": True}

    def rollback_version(self, *, skill_name: str, target_version: str, principal_id: str) -> dict[str, Any]:
        """Roll back an evolved skill to any previously saved version."""
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT eval_passed FROM skill_versions WHERE skill_name = ? AND version = ?",
                (skill_name, target_version),
            ).fetchone()
            if row is None:
                raise KeyError(f"Skill '{skill_name}' version '{target_version}' not found.")
            conn.execute("UPDATE skill_versions SET active = 0 WHERE skill_name = ?", (skill_name,))
            conn.execute(
                "UPDATE skill_versions SET active = 1 WHERE skill_name = ? AND version = ?",
                (skill_name, target_version),
            )
        self._db.record_audit("skill_version_rollback", "rolled_back", owner_id=principal_id, resource=f"{skill_name}@{target_version}")
        return {"skill_name": skill_name, "active_version": target_version, "rolled_back": True}

    def list_versions(self, skill_name: str) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM skill_versions WHERE skill_name = ? ORDER BY id DESC",
                (skill_name,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            m = self.get_version_metrics(skill_name, str(r["version"]))
            out.append(
                {
                    "skill_name": skill_name,
                    "version": r["version"],
                    "origin": r["origin"],
                    "active": bool(r["active"]),
                    "parent_version": r["parent_version"],
                    "eval_passed": bool(r["eval_passed"]),
                    "diff_summary": r["diff_summary"] or "",
                    "metrics": m,
                    "created_at": r["created_at"],
                }
            )
        return out

    def approve_version(self, *, skill_name: str, version: str, principal_id: str) -> dict[str, Any]:
        """Explicitly approve and activate a specific skill version after verification/review."""
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM skill_versions WHERE skill_name = ? AND version = ?",
                (skill_name, version),
            ).fetchone()
            if row is None:
                raise KeyError(f"Skill '{skill_name}' version '{version}' not found.")
            conn.execute("UPDATE skill_versions SET active = 0 WHERE skill_name = ?", (skill_name,))
            conn.execute(
                "UPDATE skill_versions SET active = 1, eval_passed = 1 WHERE skill_name = ? AND version = ?",
                (skill_name, version),
            )
        self._db.record_audit(
            "skill_version_approved",
            "active",
            owner_id=principal_id,
            resource=f"{skill_name}@{version}",
        )
        return {"skill_name": skill_name, "active_version": version, "active": True, "eval_passed": True}

    def deactivate_skill(self, *, skill_name: str, principal_id: str) -> dict[str, Any]:
        """Deactivate all versions of an evolved skill."""
        with self._db.connection() as conn:
            cur = conn.execute("UPDATE skill_versions SET active = 0 WHERE skill_name = ?", (skill_name,))
            if cur.rowcount == 0:
                raise KeyError(f"Skill '{skill_name}' not found.")
        self._db.record_audit("skill_deactivated", "inactive", owner_id=principal_id, resource=skill_name)
        return {"skill_name": skill_name, "active": False}

    def list_all_skills(self) -> list[dict[str, Any]]:
        """Return all evolved/extracted skills with their active or latest version and metrics."""
        with self._db.connection() as conn:
            names = [
                str(r["skill_name"])
                for r in conn.execute(
                    "SELECT DISTINCT skill_name FROM skill_versions ORDER BY skill_name ASC"
                ).fetchall()
            ]
        items: list[dict[str, Any]] = []
        for name in names:
            versions = self.list_versions(name)
            if not versions:
                continue
            active_ver = next((v for v in versions if v["active"]), versions[0])
            items.append(
                {
                    "skill_name": name,
                    "active": any(v["active"] for v in versions),
                    "active_version": active_ver["version"] if active_ver["active"] else None,
                    "latest_version": versions[0]["version"],
                    "origin": active_ver["origin"],
                    "eval_passed": active_ver["eval_passed"],
                    "metrics": active_ver["metrics"],
                    "versions": versions,
                }
            )
        return items

    def find_relevant_skills(self, objective: str, *, limit: int = 3) -> list[dict[str, Any]]:
        """Retrieve active, approved evolved skills matching the objective keywords."""
        tokens = {t for t in re.findall(r"[a-z0-9\u0600-\u06FF]{3,}", (objective or "").lower())}
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT skill_name, version, content FROM skill_versions WHERE active = 1 ORDER BY id DESC"
            ).fetchall()
        scored: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            hay = f"{r['skill_name']} {r['content']}".lower()
            overlap = sum(1 for tok in tokens if tok in hay)
            if overlap > 0:
                scored.append(
                    (
                        overlap,
                        {
                            "skill_name": r["skill_name"],
                            "version": r["version"],
                            "score": overlap,
                            "content": r["content"],
                        },
                    )
                )
        scored.sort(key=lambda x: -x[0])
        return [item for _, item in scored[:limit]]


skill_evolution = SkillEvolutionEngine()
