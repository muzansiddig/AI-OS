"""Real executable local Tool Suite with permission checks, workspace jail, SSRF validation, and audit logs.

Every tool call:
1. Validates tool existence and input arguments against a strict Pydantic schema.
2. Verifies caller principal scope and agent tool allowlist.
3. Enforces WorkspaceJail (for file/code/DB/test tools) and URLSecurityValidator (for web fetch).
4. Executes real operations (real filesystem I/O, real CSV analytics, real SVG chart creation,
   real allowlisted pytest/unittest/py_compile subprocesses, real Python AST security scan,
   real SQLite operations, real lexical memory store/retrieve).
5. Records every invocation (ALLOW/DENY/SUCCESS/ERROR) to SQLite `audit_logs`.
"""

from __future__ import annotations

import ast
import csv
import html
import json
import math
import re
import sqlite3
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError

from app.artifacts.manager import ArtifactManager, artifacts as default_artifacts
from app.memory.semantic_memory import SemanticMemoryStore, semantic_memory as default_lex_memory
from app.routing.intent_engine import RiskLevel
from app.security.auth import Principal
from app.security.sandbox import CommandPolicyError, run_allowlisted_subprocess
from app.security.url_validator import URLSecurityError, validate_url
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation, normalize_owner_id
from app.storage.database import Database, db as default_db
from app.workspace import WORKSPACE


# --- Strict Pydantic Tool Input Schemas ---


class ListDirArgs(BaseModel):
    path: str = Field(default=".", max_length=512)


class ReadFileArgs(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    max_chars: int = Field(default=16_000, ge=64, le=100_000)


class WriteFileArgs(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    content: str = Field(..., max_length=200_000)
    media_type: str = Field(default="text/plain", max_length=80)


class AnalyzeCsvArgs(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    group_by: str | None = Field(default=None, max_length=80)
    value_column: str | None = Field(default=None, max_length=80)


class ChartSvgArgs(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    title: str = Field(..., min_length=1, max_length=120)
    labels: list[str] = Field(..., min_length=1, max_length=30)
    values: list[float] = Field(..., min_length=1, max_length=30)
    unit: str = Field(default="", max_length=24)


class RunTestsArgs(BaseModel):
    cwd: str = Field(default=".", max_length=512)
    command: list[str] = Field(..., min_length=2, max_length=20)
    timeout_seconds: float = Field(default=60.0, ge=1.0, le=180.0)


class StaticScanArgs(BaseModel):
    path: str = Field(default=".", max_length=512)


class SqliteQueryArgs(BaseModel):
    db_path: str = Field(..., min_length=1, max_length=512)
    sql: str = Field(..., min_length=1, max_length=4000)
    params: list[Any] = Field(default_factory=list)
    read_only: bool = True


class MemoryStoreArgs(BaseModel):
    namespace: str = Field(default="project", pattern="^(project|preference|task|long_term)$")
    scope_id: str = Field(default="default", max_length=120)
    key: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=4000)
    tags: list[str] = Field(default_factory=list)


class MemoryRetrieveArgs(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    namespace: str | None = None
    scope_id: str | None = None
    top_k: int = Field(default=5, ge=1, le=20)


class WebFetchArgs(BaseModel):
    url: str = Field(..., min_length=8, max_length=2048)
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=30.0)


class ProjectStructureArgs(BaseModel):
    path: str = Field(default=".", max_length=512)
    max_depth: int = Field(default=4, ge=1, le=8)


class JsSyntaxArgs(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)


class DependencyInspectArgs(BaseModel):
    path: str = Field(default=".", max_length=512)


class ApiContractVerifyArgs(BaseModel):
    backend_file: str = Field(..., min_length=1, max_length=512)
    frontend_js_file: str = Field(..., min_length=1, max_length=512)


TOOL_SCHEMAS: dict[str, tuple[type[BaseModel], RiskLevel, str]] = {
    "workspace_list_dir": (ListDirArgs, RiskLevel.LOW, "List files inside the jailed workspace."),
    "workspace_read_file": (ReadFileArgs, RiskLevel.LOW, "Read a text file inside the jailed workspace."),
    "workspace_write_file": (WriteFileArgs, RiskLevel.MEDIUM, "Write a file inside the jailed workspace and register it as an artifact."),
    "data_analyze_csv": (AnalyzeCsvArgs, RiskLevel.LOW, "Inspect, validate, and compute reproducible statistics on a workspace CSV dataset."),
    "chart_generate_svg": (ChartSvgArgs, RiskLevel.LOW, "Generate a real SVG visualization chart and save it as a workspace artifact."),
    "sandbox_run_tests": (RunTestsArgs, RiskLevel.MEDIUM, "Execute strictly allowlisted pytest/unittest/py_compile tests in a scrubbed subprocess."),
    "security_static_scan": (StaticScanArgs, RiskLevel.LOW, "Perform real Python AST + pattern security scanning on workspace source code."),
    "sqlite_workspace_query": (SqliteQueryArgs, RiskLevel.MEDIUM, "Execute parameterized SQLite queries against a workspace-jailed database."),
    "memory_store": (MemoryStoreArgs, RiskLevel.LOW, "Persist owner-scoped project, task, or preference memory."),
    "memory_retrieve": (MemoryRetrieveArgs, RiskLevel.LOW, "Search owner-scoped memory via lexical BM25 + character n-gram retrieval."),
    "web_fetch_safe": (WebFetchArgs, RiskLevel.MEDIUM, "SSRF-validated HTTP GET fetch for public web pages."),
    "project_structure_inspect": (ProjectStructureArgs, RiskLevel.LOW, "Recursively inspect workspace project structure, file counts, and line counts."),
    "js_syntax_validate": (JsSyntaxArgs, RiskLevel.LOW, "Validate JavaScript syntax using `node --check` in a scrubbed subprocess."),
    "dependency_inspect": (DependencyInspectArgs, RiskLevel.LOW, "Inspect Python/Node dependency manifests inside the workspace."),
    "api_contract_verify": (ApiContractVerifyArgs, RiskLevel.LOW, "Cross-check backend FastAPI routes against frontend fetch() API calls."),
}


@dataclass
class ToolCallOutcome:
    tool_name: str
    success: bool
    output: dict[str, Any]
    duration_ms: float
    error: str | None = None
    artifact: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool_name,
            "success": self.success,
            "output": self.output,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "artifact": self.artifact,
        }


_SECRET_PATTERNS = (
    (re.compile(r"(?:api[_-]?key|secret|password|token)\s*=\s*['\"][A-Za-z0-9_\-]{8,}['\"]", re.IGNORECASE), "hardcoded_secret"),
    (re.compile(r"f['\"][^'\"]*(?:SELECT|INSERT|UPDATE|DELETE)\b[^'\"]*\{", re.IGNORECASE), "sql_fstring_injection"),
)


class LocalToolExecutor:
    """Executes real local workspace, analytics, testing, security, DB, and memory tools safely."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        database: Database | None = None,
        artifact_mgr: ArtifactManager | None = None,
        memory_store: SemanticMemoryStore | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self.jail = WorkspaceJail(self.workspace_root)
        self._db = database or default_db
        self._artifacts = artifact_mgr or default_artifacts
        self._memory = memory_store or default_lex_memory

    @staticmethod
    def list_executable_tools() -> list[dict[str, Any]]:
        return [
            {
                "tool_id": name,
                "description": desc,
                "risk_level": risk.value,
                "input_schema": schema.model_json_schema(),
            }
            for name, (schema, risk, desc) in TOOL_SCHEMAS.items()
        ]

    def execute(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        principal: Principal,
        allowed_tools: set[str] | frozenset[str] | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        request_id: str | None = None,
        agent_id: str = "direct",
    ) -> ToolCallOutcome:
        t0 = time.monotonic()

        if tool_name not in TOOL_SCHEMAS:
            return self._fail(tool_name, f"Unknown tool '{tool_name}'.", principal, request_id, agent_id, t0)

        if allowed_tools is not None and tool_name not in allowed_tools:
            return self._fail(
                tool_name,
                f"Agent '{agent_id}' is not permitted to invoke tool '{tool_name}'.",
                principal,
                request_id,
                agent_id,
                t0,
            )

        if not principal.has_scope("chat"):
            return self._fail(tool_name, "Principal lacks required execution scope.", principal, request_id, agent_id, t0)

        schema_cls, _risk, _desc = TOOL_SCHEMAS[tool_name]
        try:
            validated = schema_cls.model_validate(arguments)
        except ValidationError as exc:
            return self._fail(
                tool_name,
                f"Invalid tool arguments ({exc.error_count()} validation error(s)).",
                principal,
                request_id,
                agent_id,
                t0,
            )

        try:
            handler = getattr(self, f"_tool_{tool_name}")
            output, artifact = handler(
                validated,
                principal=principal,
                session_id=session_id,
                task_id=task_id,
                agent_id=agent_id,
            )
            dur = round((time.monotonic() - t0) * 1000.0, 2)
            self._db.record_audit(
                event_type="tool_execute",
                outcome="success",
                owner_id=principal.owner_id,
                request_id=request_id,
                resource=tool_name,
                details={"agent_id": agent_id, "duration_ms": dur},
            )
            return ToolCallOutcome(
                tool_name=tool_name,
                success=True,
                output=output,
                duration_ms=dur,
                artifact=artifact,
            )
        except (WorkspaceViolation, URLSecurityError, CommandPolicyError, PermissionError) as exc:
            return self._fail(tool_name, f"Security policy blocked tool: {exc}", principal, request_id, agent_id, t0)
        except Exception as exc:
            return self._fail(tool_name, f"Tool execution error: {str(exc)[:240]}", principal, request_id, agent_id, t0)

    def _fail(
        self,
        tool_name: str,
        error: str,
        principal: Principal,
        request_id: str | None,
        agent_id: str,
        t0: float,
    ) -> ToolCallOutcome:
        dur = round((time.monotonic() - t0) * 1000.0, 2)
        self._db.record_audit(
            event_type="tool_execute",
            outcome="denied_or_error",
            owner_id=principal.owner_id,
            request_id=request_id,
            resource=tool_name,
            details={"agent_id": agent_id, "error": error[:200]},
        )
        return ToolCallOutcome(tool_name=tool_name, success=False, output={}, duration_ms=dur, error=error)

    # --- Concrete Real Tool Implementations ---

    def _tool_workspace_list_dir(
        self,
        args: ListDirArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        target = (
            self.jail.resolve_owner_path(principal.owner_id, args.path)
            if args.path not in {".", ""}
            else self.workspace_root
        )
        if not target.exists() or not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {args.path}")
        owner_slug = normalize_owner_id(principal.owner_id).lower()
        entries = []
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
            if item.name.startswith(".env") or item.name in {".git", "logs", "projects", "runtime_data", ".ephemeral_key"}:
                continue
            if item.name in {"ai_os.db", "ai_os.db-wal", "ai_os.db-shm"}:
                continue
            if target.name.lower() == "owners" and item.name.lower() != owner_slug:
                continue
            entries.append(
                {
                    "name": item.name,
                    "path": item.relative_to(self.workspace_root).as_posix(),
                    "type": "dir" if item.is_dir() else "file",
                    "size_bytes": item.stat().st_size,
                }
            )
        return {"directory": target.relative_to(self.workspace_root).as_posix(), "entries": entries}, None

    def _tool_workspace_read_file(
        self,
        args: ReadFileArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        target = self.jail.resolve_owner_path(principal.owner_id, args.path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {args.path}")
        raw = target.read_text(encoding="utf-8", errors="replace")
        return {
            "path": target.relative_to(self.workspace_root).as_posix(),
            "size_bytes": target.stat().st_size,
            "truncated": len(raw) > args.max_chars,
            "content": raw[: args.max_chars],
        }, None

    def _tool_workspace_write_file(
        self,
        args: WriteFileArgs,
        *,
        principal: Principal,
        session_id: str | None,
        task_id: str | None,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        target = self.jail.resolve_owner_path(principal.owner_id, args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.content, encoding="utf-8")
        art = self._artifacts.register(
            principal.owner_id,
            target,
            session_id=session_id,
            task_id=task_id,
            media_type=args.media_type,
        )
        return {
            "path": target.relative_to(self.workspace_root).as_posix(),
            "bytes_written": target.stat().st_size,
            "artifact_id": art["artifact_id"] if art else None,
        }, art

    def _tool_data_analyze_csv(
        self,
        args: AnalyzeCsvArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        target = self.jail.resolve_owner_path(principal.owner_id, args.path)
        if not target.is_file():
            raise FileNotFoundError(f"CSV file not found: {args.path}")

        with target.open("r", encoding="utf-8", errors="replace", newline="") as fh:
            reader = csv.DictReader(fh)
            columns = list(reader.fieldnames or [])
            rows = list(reader)

        missing_per_col: dict[str, int] = {c: 0 for c in columns}
        numeric_cols: dict[str, list[float]] = {c: [] for c in columns}
        seen_rows: set[tuple[str, ...]] = set()
        duplicate_rows = 0

        for row in rows:
            sig = tuple((row.get(c) or "").strip() for c in columns)
            if sig in seen_rows:
                duplicate_rows += 1
            seen_rows.add(sig)
            for c in columns:
                val = (row.get(c) or "").strip()
                if val == "" or val.lower() in {"n/a", "null", "none", "nan"}:
                    missing_per_col[c] += 1
                    continue
                try:
                    numeric_cols[c].append(float(val))
                except ValueError:
                    pass

        stats_summary: dict[str, dict[str, float | int]] = {}
        active_numeric: list[str] = []
        for col, vals in numeric_cols.items():
            if len(vals) >= max(1, len(rows) // 2) and vals:
                active_numeric.append(col)
                stats_summary[col] = {
                    "count": len(vals),
                    "sum": round(sum(vals), 4),
                    "mean": round(statistics.mean(vals), 4),
                    "median": round(statistics.median(vals), 4),
                    "stdev": round(statistics.stdev(vals), 4) if len(vals) >= 2 else 0.0,
                    "min": round(min(vals), 4),
                    "max": round(max(vals), 4),
                }

        # Reproducible Pearson correlations between numeric columns
        correlations: dict[str, float] = {}
        for i in range(len(active_numeric)):
            for j in range(i + 1, len(active_numeric)):
                c1, c2 = active_numeric[i], active_numeric[j]
                pairs: list[tuple[float, float]] = []
                for row in rows:
                    try:
                        pairs.append((float(row[c1]), float(row[c2])))
                    except (ValueError, TypeError, KeyError):
                        pass
                if len(pairs) >= 3:
                    xs = [p[0] for p in pairs]
                    ys = [p[1] for p in pairs]
                    mx, my = statistics.mean(xs), statistics.mean(ys)
                    num = sum((x - mx) * (y - my) for x, y in pairs)
                    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
                    if den > 1e-9:
                        correlations[f"{c1}__vs__{c2}"] = round(num / den, 4)

        grouped: dict[str, dict[str, float | int]] = {}
        if args.group_by and args.group_by in columns:
            val_col = args.value_column if args.value_column in active_numeric else (active_numeric[0] if active_numeric else None)
            buckets: dict[str, list[float]] = defaultdict(list)
            for row in rows:
                key = (row.get(args.group_by) or "UNKNOWN").strip() or "UNKNOWN"
                if val_col:
                    try:
                        buckets[key].append(float(row[val_col]))
                    except (ValueError, TypeError, KeyError):
                        pass
                else:
                    buckets[key].append(1.0)
            for k, vals in sorted(buckets.items()):
                grouped[k] = {
                    "count": len(vals),
                    "sum": round(sum(vals), 4),
                    "mean": round(statistics.mean(vals), 4) if vals else 0.0,
                }

        return {
            "path": target.relative_to(self.workspace_root).as_posix(),
            "row_count": len(rows),
            "columns": columns,
            "validation": {
                "missing_values": missing_per_col,
                "total_missing": sum(missing_per_col.values()),
                "duplicate_rows": duplicate_rows,
            },
            "numeric_statistics": stats_summary,
            "correlations": correlations,
            "grouped_summary": grouped,
        }, None

    def _tool_chart_generate_svg(
        self,
        args: ChartSvgArgs,
        *,
        principal: Principal,
        session_id: str | None,
        task_id: str | None,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        if len(args.labels) != len(args.values):
            raise ValueError("labels and values must have identical lengths.")
        target = self.jail.resolve_owner_path(principal.owner_id, args.path)
        if target.suffix.lower() != ".svg":
            target = target.with_suffix(".svg")
        target.parent.mkdir(parents=True, exist_ok=True)

        width, height = 720, 380
        pad_l, pad_r, pad_t, pad_b = 70, 30, 50, 75
        plot_w = width - pad_l - pad_r
        plot_h = height - pad_t - pad_b
        max_val = max(max(args.values), 1.0)
        n = len(args.values)
        bar_gap = 12
        bar_w = max(14, (plot_w - bar_gap * (n + 1)) / n)

        bars_svg: list[str] = []
        for idx, (label, val) in enumerate(zip(args.labels, args.values)):
            bar_h = max(2.0, (max(0.0, val) / max_val) * plot_h)
            x = pad_l + bar_gap + idx * (bar_w + bar_gap)
            y = pad_t + (plot_h - bar_h)
            safe_lbl = html.escape(str(label)[:18])
            val_txt = f"{val:,.1f}{html.escape(args.unit)}"
            bars_svg.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" rx="4" fill="#3b82f6"/>'
                f'<text x="{x + bar_w / 2:.1f}" y="{y - 6:.1f}" text-anchor="middle" font-size="11" fill="#e6edf3">{val_txt}</text>'
                f'<text x="{x + bar_w / 2:.1f}" y="{height - 32}" text-anchor="middle" font-size="11" fill="#9fb0c3">{safe_lbl}</text>'
            )

        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">\n'
            f'  <rect width="100%" height="100%" fill="#0f1419"/>\n'
            f'  <text x="{width / 2:.0f}" y="28" text-anchor="middle" font-size="16" font-weight="bold" fill="#e6edf3">{html.escape(args.title)}</text>\n'
            f'  <line x1="{pad_l}" y1="{pad_t}" x2="{pad_l}" y2="{pad_t + plot_h}" stroke="#334155" stroke-width="1.5"/>\n'
            f'  <line x1="{pad_l}" y1="{pad_t + plot_h}" x2="{width - pad_r}" y2="{pad_t + plot_h}" stroke="#334155" stroke-width="1.5"/>\n'
            f'  {"".join(bars_svg)}\n'
            f"</svg>\n"
        )
        target.write_text(svg, encoding="utf-8")
        art = self._artifacts.register(
            principal.owner_id,
            target,
            session_id=session_id,
            task_id=task_id,
            media_type="image/svg+xml",
        )
        return {
            "path": target.relative_to(self.workspace_root).as_posix(),
            "bars": n,
            "bytes_written": target.stat().st_size,
            "artifact_id": art["artifact_id"] if art else None,
        }, art

    def _tool_sandbox_run_tests(
        self,
        args: RunTestsArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        cwd = (
            self.jail.resolve_owner_path(principal.owner_id, args.cwd)
            if args.cwd not in {".", ""}
            else self.workspace_root
        )
        if not cwd.is_dir():
            raise FileNotFoundError(f"Test working directory does not exist: {args.cwd}")
        res = run_allowlisted_subprocess(args.command, cwd=cwd, timeout=args.timeout_seconds)
        return {
            "command": res.command,
            "returncode": res.returncode,
            "passed": res.passed,
            "timed_out": res.timed_out,
            "output": res.output[-8000:],
        }, None

    def _tool_security_static_scan(
        self,
        args: StaticScanArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        owner_slug = normalize_owner_id(principal.owner_id).lower()
        target = (
            self.jail.resolve_owner_path(principal.owner_id, args.path)
            if args.path not in {".", ""}
            else self.workspace_root
        )
        raw_files = [target] if target.is_file() else sorted(target.rglob("*.py"))
        py_files: list[Path] = []
        for f in raw_files:
            rel_parts = f.relative_to(self.workspace_root).parts
            if rel_parts and rel_parts[0].lower() == "projects":
                continue
            if len(rel_parts) >= 2 and rel_parts[0].lower() == "owners" and rel_parts[1].lower() != owner_slug:
                continue
            py_files.append(f)
        findings: list[dict[str, Any]] = []

        for py_file in py_files[:100]:
            rel = py_file.relative_to(self.workspace_root).as_posix()
            text = py_file.read_text(encoding="utf-8", errors="replace")
            # Pattern checks
            for pat, rule in _SECRET_PATTERNS:
                for m in pat.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    findings.append({"file": rel, "line": line_no, "severity": "HIGH", "rule": rule})
            # AST checks
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError as exc:
                findings.append({"file": rel, "line": exc.lineno or 1, "severity": "HIGH", "rule": "syntax_error"})
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    fn_name = ""
                    if isinstance(node.func, ast.Name):
                        fn_name = node.func.id
                    elif isinstance(node.func, ast.Attribute):
                        fn_name = node.func.attr
                    if fn_name in {"eval", "exec"}:
                        findings.append({"file": rel, "line": node.lineno, "severity": "CRITICAL", "rule": f"dangerous_{fn_name}"})
                    if fn_name in {"system", "popen"}:
                        findings.append({"file": rel, "line": node.lineno, "severity": "HIGH", "rule": f"os_{fn_name}"})
                    if fn_name in {"run", "Popen", "call"}:
                        for kw in node.keywords:
                            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                findings.append({"file": rel, "line": node.lineno, "severity": "CRITICAL", "rule": "subprocess_shell_true"})

        return {
            "files_scanned": len(py_files),
            "finding_count": len(findings),
            "passed": len(findings) == 0,
            "findings": findings,
        }, None

    def _tool_sqlite_workspace_query(
        self,
        args: SqliteQueryArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        db_file = self.jail.resolve_owner_path(principal.owner_id, args.db_path)
        db_file.parent.mkdir(parents=True, exist_ok=True)
        sql_clean = args.sql.strip()
        if args.read_only and not re.match(r"^(?:SELECT|PRAGMA|EXPLAIN)\b", sql_clean, re.IGNORECASE):
            raise PermissionError("Read-only mode permits SELECT/PRAGMA/EXPLAIN queries only.")
        conn = sqlite3.connect(str(db_file), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            cur = conn.execute(sql_clean, tuple(args.params))
            if cur.description:
                rows = [dict(r) for r in cur.fetchall()[:200]]
                return {"rows": rows, "row_count": len(rows)}, None
            conn.commit()
            return {"rowcount": cur.rowcount}, None
        finally:
            conn.close()

    def _tool_memory_store(
        self,
        args: MemoryStoreArgs,
        *,
        principal: Principal,
        task_id: str | None = None,
        agent_id: str | None = None,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        saved = self._memory.upsert(
            owner_id=principal.owner_id,
            namespace=args.namespace,  # type: ignore[arg-type]
            key=args.key,
            content=args.content,
            scope_id=args.scope_id,
            tags=args.tags,
            force_enable=True,
            source_agent_id=agent_id,
            source_task_id=task_id,
        )
        return {"stored": saved}, None

    def _tool_memory_retrieve(
        self,
        args: MemoryRetrieveArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        hits = self._memory.search(
            owner_id=principal.owner_id,
            query=args.query,
            namespace=args.namespace,
            scope_id=args.scope_id,
            top_k=args.top_k,
        )
        return {"retrieval_method": "lexical_bm25_char_ngram", "results": hits}, None

    def _tool_web_fetch_safe(self, args: WebFetchArgs, **_: Any) -> tuple[dict[str, Any], dict | None]:
        safe_url = validate_url(args.url)
        resp = httpx.get(safe_url, timeout=args.timeout_seconds, follow_redirects=False)
        return {
            "url": safe_url,
            "status_code": resp.status_code,
            "trusted": False,
            "content_preview": resp.text[:4000],
        }, None

    def _tool_project_structure_inspect(
        self,
        args: ProjectStructureArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        owner_slug = normalize_owner_id(principal.owner_id).lower()
        base = (
            self.jail.resolve_owner_path(principal.owner_id, args.path)
            if args.path not in {".", ""}
            else self.workspace_root
        )
        if not base.is_dir():
            raise FileNotFoundError(f"Directory not found: {args.path}")
        files: list[dict[str, Any]] = []
        total_lines = 0
        for p in sorted(base.rglob("*")):
            if any(part in {"__pycache__", ".pytest_cache", ".git", "node_modules", ".venv", "logs", "runtime_data"} for part in p.parts):
                continue
            if p.name.startswith(".env") and p.name != ".env.example":
                continue
            ws_parts = p.relative_to(self.workspace_root).parts
            if ws_parts and ws_parts[0].lower() == "projects":
                continue
            if len(ws_parts) >= 2 and ws_parts[0].lower() == "owners" and ws_parts[1].lower() != owner_slug:
                continue
            rel = p.relative_to(base)
            if len(rel.parts) > args.max_depth or not p.is_file():
                continue
            lines = 0
            if p.suffix.lower() in {".py", ".js", ".html", ".css", ".json", ".md", ".toml", ".txt"} and p.stat().st_size <= 500_000:
                lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
                total_lines += lines
            files.append({"path": rel.as_posix(), "size_bytes": p.stat().st_size, "lines": lines})
        return {"root": base.relative_to(self.workspace_root).as_posix(), "file_count": len(files), "total_lines": total_lines, "files": files[:150]}, None

    def _tool_js_syntax_validate(
        self,
        args: JsSyntaxArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        import shutil, subprocess
        from app.security.sandbox import scrubbed_environment

        target = self.jail.resolve_owner_path(principal.owner_id, args.path)
        if not target.is_file():
            raise FileNotFoundError(f"JavaScript file not found: {args.path}")
        node_bin = shutil.which("node")
        if not node_bin:
            return {"valid": False, "error": "node_not_installed", "path": args.path}, None
        proc = subprocess.run(
            [node_bin, "--check", str(target)],
            cwd=target.parent,
            capture_output=True,
            text=True,
            timeout=15.0,
            shell=False,
            env=scrubbed_environment(self.workspace_root),
        )
        return {
            "path": target.relative_to(self.workspace_root).as_posix(),
            "valid": proc.returncode == 0,
            "returncode": proc.returncode,
            "stderr": (proc.stderr or "")[:2000],
        }, None

    def _tool_dependency_inspect(
        self,
        args: DependencyInspectArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        base = (
            self.jail.resolve_owner_path(principal.owner_id, args.path)
            if args.path not in {".", ""}
            else self.workspace_root
        )
        manifests: dict[str, Any] = {}
        for name in ("pyproject.toml", "requirements.txt", "package.json"):
            candidate = base / name
            if candidate.is_file():
                manifests[name] = candidate.read_text(encoding="utf-8", errors="replace")[:4000]
        return {"root": base.relative_to(self.workspace_root).as_posix(), "manifests_found": sorted(manifests.keys()), "manifests": manifests}, None

    def _tool_api_contract_verify(
        self,
        args: ApiContractVerifyArgs,
        *,
        principal: Principal,
        **_: Any,
    ) -> tuple[dict[str, Any], dict | None]:
        be = self.jail.resolve_owner_path(principal.owner_id, args.backend_file)
        fe = self.jail.resolve_owner_path(principal.owner_id, args.frontend_js_file)
        if not be.is_file():
            raise FileNotFoundError(f"Backend file not found: {args.backend_file}")
        if not fe.is_file():
            raise FileNotFoundError(f"Frontend JS file not found: {args.frontend_js_file}")

        be_src = be.read_text(encoding="utf-8", errors="replace")
        fe_src = fe.read_text(encoding="utf-8", errors="replace")

        # Extract FastAPI decorator routes (@app.get("/api/v1/...") or @router.post(...))
        be_routes = set(re.findall(r"@\w+\.(?:get|post|put|patch|delete)\(\s*['\"]([^'\"]+)['\"]", be_src))
        # Normalize path parameters ({task_id} -> {param})
        def _norm(route: str) -> str:
            r = route.split("?", 1)[0].rstrip("/") or "/"
            r = re.sub(r"\{[^}]+\}", "{param}", r)
            r = re.sub(r"\$\{[^}]+\}", "{param}", r)
            return r

        norm_be = {_norm(r) for r in be_routes}
        # Match actual API calls (e.g. fetch("/api/...") or api("/api/...")), ignoring bare prefix constants like "/api/v1"
        fe_calls = [
            c
            for c in re.findall(r"['\"`](/api/[^'\"`?]+)", fe_src)
            if not re.fullmatch(r"/api/v\d+", c.rstrip("/"))
        ]
        unmatched: list[str] = []
        matched: list[str] = []
        for raw_call in sorted(set(fe_calls)):
            nc = _norm(raw_call)
            if nc in norm_be:
                matched.append(raw_call)
            else:
                unmatched.append(raw_call)

        return {
            "backend_route_count": len(be_routes),
            "frontend_api_calls": sorted(set(fe_calls)),
            "matched_calls": matched,
            "unmatched_calls": unmatched,
            "contract_valid": len(matched) > 0 and len(unmatched) == 0,
        }, None
