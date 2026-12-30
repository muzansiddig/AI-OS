"""Hardened, isolated orchestration for AI-OS source-code improvement.

Security architecture:
1. Concurrent-job locking (only one self-improvement run may execute at a time).
2. Repository-only containment with isolated staging copy (no direct writes to live repo
   during untrusted edits; protected paths like .git, hooks, .env, .github/workflows,
   .ssh, .aws are never copied into writable staging or promoted back).
3. Strict command allowlist (python -m unittest/pytest/compileall/py_compile) — replaces
   bypassable executable deny-lists and explicitly blocks `python -c`.
4. Full-filesystem integrity snapshot diffing (detects untracked, ignored, hidden, and
   .git/hooks modifications beyond Git's tracked index).
5. Protected-path validation runs BEFORE executing any test or validation command.
6. Automatic rollback on protected-path violations or failed runs.
7. Hard overall execution timeout, bounded iterations, reproducible unified diff,
   and SQLite audit logging.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import shutil
import tempfile
import threading

from app.core.logger import logger
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from app.schemas.self_improvement import SelfImprovementReport, SelfImprovementRequest
from app.security.sandbox import (
    CommandPolicyError,
    MAX_OUTPUT_CHARS,
    run_allowlisted_subprocess,
    scrubbed_environment,
    validate_allowlisted_test_command,
)
from app.security.workspace_jail import (
    diff_filesystem_snapshots,
    is_protected_relative_path,
    snapshot_filesystem,
)
from app.services.dispatcher import dispatcher
from app.storage.database import Database, db as default_db

DEFAULT_MAX_ITERATIONS = 5
DEFAULT_COMMAND_TIMEOUT = 120.0
DEFAULT_OVERALL_TIMEOUT = 600.0

_STAGING_IGNORE_NAMES = {
    ".git",
    ".env",
    ".ssh",
    ".aws",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
}


@dataclass(frozen=True)
class CommandResult:
    command: str
    returncode: int
    output: str
    timed_out: bool = False

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class PolicyViolation(ValueError):
    """Raised before or during execution when an assisted-mode security boundary is crossed."""


class ConcurrentJobError(RuntimeError):
    """Raised when another self-improvement run is already active."""


Executor = Callable[[list[str], Path, float], Awaitable[CommandResult]]
SyncExecutor = Callable[[list[str], Path, float], CommandResult]
OpenHandsRunner = Callable[[dict], Awaitable[dict]]
SyncEditorFn = Callable[[Path, int, str], dict]


def create_isolated_staging(repository: Path) -> Path:
    """Create a filesystem-isolated copy of `repository` excluding .git, .env, and secrets."""
    staging_root = Path(tempfile.mkdtemp(prefix="ai_os_self_improve_")).resolve()
    target = staging_root / "repo"

    def _ignore(dirpath: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        rel_dir = Path(dirpath).resolve().relative_to(repository.resolve()).as_posix()
        for name in names:
            if name in _STAGING_IGNORE_NAMES:
                ignored.add(name)
                continue
            if name.startswith(".env.") and name != ".env.example":
                ignored.add(name)
                continue
            rel = f"{rel_dir}/{name}" if rel_dir != "." else name
            if is_protected_relative_path(rel):
                ignored.add(name)
        return ignored

    shutil.copytree(repository, target, ignore=_ignore, symlinks=False)
    return target


def compute_reproducible_diff(original_root: Path, staged_root: Path, changed_files: list[str]) -> str:
    """Build a reproducible unified diff between original repository and isolated staging copy."""
    chunks: list[str] = []
    for rel in sorted(changed_files):
        if is_protected_relative_path(rel):
            continue
        orig_file = original_root / rel
        new_file = staged_root / rel
        orig_lines = (
            orig_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            if orig_file.is_file()
            else []
        )
        new_lines = (
            new_file.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            if new_file.is_file()
            else []
        )
        diff = difflib.unified_diff(
            orig_lines,
            new_lines,
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
        chunks.extend(diff)
    return "".join(chunks)


def promote_staged_changes(original_root: Path, staged_root: Path, diff_map: dict[str, list[str]]) -> list[str]:
    """Safely promote verified non-protected edits from isolated staging with symlink/escape checks & atomic-style rollback."""
    orig_base = original_root.resolve()
    staged_base = staged_root.resolve()
    all_paths = diff_map["created"] + diff_map["modified"] + diff_map["deleted"]

    # Phase 1: Validate EVERY path BEFORE mutating a single file in original_root
    validated_writes: list[tuple[str, Path, Path]] = []
    validated_deletes: list[tuple[str, Path]] = []

    for rel in all_paths:
        if is_protected_relative_path(rel):
            raise PolicyViolation(f"Refusing to promote protected path: {rel}")

    for rel in diff_map["created"] + diff_map["modified"]:
        raw_src = staged_base / rel
        if raw_src.is_symlink():
            raise PolicyViolation(f"Refusing to promote symlink from staging: {rel}")
        # Reject any symlinked parent component inside staging
        cur = raw_src.parent
        while cur != staged_base and cur != cur.parent:
            if cur.is_symlink():
                raise PolicyViolation(f"Refusing to traverse symlinked directory in staging: {rel}")
            cur = cur.parent
        resolved_src = raw_src.resolve()
        if not resolved_src.is_relative_to(staged_base):
            raise PolicyViolation(f"Refusing to promote file escaping staging root: {rel}")
        dst = (orig_base / rel).resolve()
        if not dst.is_relative_to(orig_base):
            raise PolicyViolation(f"Refusing to write outside repository: {rel}")
        validated_writes.append((rel, resolved_src, dst))

    for rel in diff_map["deleted"]:
        dst = (orig_base / rel).resolve()
        if not dst.is_relative_to(orig_base):
            raise PolicyViolation(f"Refusing to delete outside repository: {rel}")
        validated_deletes.append((rel, dst))

    # Phase 2: Backup existing live targets so mid-promotion failure rolls back cleanly
    backups: dict[Path, bytes | None] = {}
    for _rel, _src, dst in validated_writes:
        backups[dst] = dst.read_bytes() if dst.is_file() else None
    for _rel, dst in validated_deletes:
        backups[dst] = dst.read_bytes() if dst.is_file() else None

    promoted: list[str] = []
    try:
        for rel, src, dst in validated_writes:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            promoted.append(rel)

        for rel, dst in validated_deletes:
            if dst.is_file():
                dst.unlink()
                promoted.append(rel)
    except Exception:
        # Restore every touched file to pre-promotion state
        for dst, prev_bytes in backups.items():
            try:
                if prev_bytes is None:
                    if dst.is_file():
                        dst.unlink()
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(prev_bytes)
            except OSError:
                pass
        raise

    return sorted(set(promoted))


class SelfImprovementEngine:
    """Bounded, locked, isolated self-improvement orchestrator."""

    def __init__(
        self,
        openhands_runner: OpenHandsRunner | None = None,
        command_executor: Executor | None = None,
        database: Database | None = None,
        repository_root: Path | None = None,
    ) -> None:
        self._openhands_runner = openhands_runner or self._dispatch_openhands
        self._command_executor = command_executor or self._execute_command
        self._db = database or default_db
        self._repository_root = repository_root
        self._job_lock = threading.Lock()

    def execute_isolated_sync(
        self,
        request: SelfImprovementRequest,
        editor_fn: SyncEditorFn,
        sync_executor: SyncExecutor | None = None,
        owner_id: str = "local_user",
        request_id: str | None = None,
    ) -> SelfImprovementReport:
        """Synchronous isolated self-improvement pipeline (used directly by tests & sync workers).

        Enforces:
        - Concurrent-job lock (no overlapping runs)
        - Command allowlist before any execution
        - Isolated temporary staging copy (primary filesystem isolation)
        - Full-filesystem snapshot diffing (detects hidden/ignored/protected modifications)
        - Protected-path validation BEFORE running tests
        - Rollback (staging discarded, original repository untouched) on any failure/violation
        """
        report = SelfImprovementReport(status="failed", task=request.task, isolated_staging_used=True)
        if not self._job_lock.acquire(blocking=False):
            report.status = "rejected"
            report.errors.append("Another self-improvement job is already running; concurrent jobs are blocked.")
            self._record_audit(owner_id, request_id, "rejected_concurrent", report)
            return report

        staging_dir: Path | None = None
        deadline = time.monotonic() + (request.timeout_seconds or DEFAULT_OVERALL_TIMEOUT)
        try:
            repository = self._resolve_repository(request.repository, require_git=False)
            max_iterations = request.max_iterations or self._configured_max_iterations()
            test_commands = request.test_commands or self._discover_test_commands(repository)
            validation_commands = request.validation_commands
            if not test_commands:
                raise PolicyViolation(
                    "No test command was supplied or safely discovered; test-driven validation is required."
                )
            self._validate_commands(test_commands + validation_commands, repository)

            staging_dir = create_isolated_staging(repository)
            before_snapshot = snapshot_filesystem(staging_dir, include_git_metadata=True)
            runner = sync_executor or self._execute_command_sync

            failure_context = ""
            final_diff_map: dict[str, list[str]] = {"created": [], "modified": [], "deleted": []}
            final_changed: list[str] = []

            for iteration in range(1, max_iterations + 1):
                if time.monotonic() >= deadline:
                    report.status = "failed"
                    report.errors.append("Self-improvement execution exceeded overall timeout budget.")
                    break

                report.iterations = iteration
                agent_result = editor_fn(staging_dir, iteration, failure_context)
                if not self._service_succeeded(agent_result):
                    failure_context = self._service_error(agent_result)
                    report.errors.append(f"Editor iteration {iteration}: {failure_context}")
                    continue

                # CRITICAL SECURITY ORDERING: inspect ALL filesystem changes & validate protected
                # paths BEFORE running any test or validation commands!
                after_snapshot = snapshot_filesystem(staging_dir, include_git_metadata=True)
                diff_map = diff_filesystem_snapshots(before_snapshot, after_snapshot)
                changed_files = sorted(set(diff_map["created"] + diff_map["modified"] + diff_map["deleted"]))
                final_diff_map = diff_map
                final_changed = changed_files

                policy_errors = self._validate_changed_paths(changed_files)
                if policy_errors:
                    report.errors.extend(policy_errors)
                    report.files_changed = changed_files
                    report.status = "failed"
                    report.validation = False
                    report.rolled_back = True
                    break

                # Run tests inside isolated staging directory only AFTER protected-path check passes
                test_results: list[CommandResult] = []
                for cmd in test_commands:
                    res = runner(cmd, staging_dir, min(DEFAULT_COMMAND_TIMEOUT, max(1.0, deadline - time.monotonic())))
                    test_results.append(res)
                    if not res.passed:
                        break
                report.tests.executed.extend(r.command for r in test_results)
                report.tests.passed = bool(test_results) and all(r.passed for r in test_results)

                validation_results: list[CommandResult] = []
                if report.tests.passed:
                    for cmd in validation_commands:
                        res = runner(
                            cmd, staging_dir, min(DEFAULT_COMMAND_TIMEOUT, max(1.0, deadline - time.monotonic()))
                        )
                        validation_results.append(res)
                        if not res.passed:
                            break

                diff_text = compute_reproducible_diff(repository, staging_dir, changed_files)
                validation_passed = (
                    bool(diff_text.strip())
                    and not policy_errors
                    and all(r.passed for r in validation_results)
                )
                report.validation = report.tests.passed and validation_passed
                report.files_changed = changed_files
                report.git_diff = diff_text

                if report.validation:
                    promote_staged_changes(repository, staging_dir, final_diff_map)
                    report.status = "completed"
                    break

                current_errors = self._failures(test_results, "test") + self._failures(
                    validation_results, "validation"
                )
                if not diff_text.strip():
                    current_errors.append("Editor produced no source-code diff.")
                report.errors.extend(current_errors)
                failure_context = "\n\n".join(current_errors)[-MAX_OUTPUT_CHARS:]
            else:
                report.status = "incomplete"

            if report.status != "completed" and request.rollback_on_failure:
                # Because all edits happened inside isolated staging_dir, discarding staging_dir
                # guarantees atomic zero-residue rollback of the live repository!
                report.rolled_back = True

        except (PolicyViolation, CommandPolicyError, RuntimeError, OSError, ValueError) as exc:
            report.status = "failed"
            report.errors.append(str(exc))
            report.rolled_back = True
        finally:
            if staging_dir and staging_dir.parent.exists():
                shutil.rmtree(staging_dir.parent, ignore_errors=True)
            self._job_lock.release()
            self._record_audit(owner_id, request_id, report.status, report)

        return report

    async def execute(
        self,
        request: SelfImprovementRequest,
        owner_id: str = "local_user",
        request_id: str | None = None,
    ) -> SelfImprovementReport:
        """Async self-improvement entrypoint using isolated temporary staging & guaranteed rollback (P0.3)."""
        report = SelfImprovementReport(status="failed", task=request.task, isolated_staging_used=True)
        if not self._job_lock.acquire(blocking=False):
            report.status = "rejected"
            report.errors.append("Another self-improvement job is already running; concurrent jobs are blocked.")
            self._record_audit(owner_id, request_id, "rejected_concurrent", report)
            return report

        staging_dir: Path | None = None
        try:
            repository = self._resolve_repository(request.repository, require_git=True)
            max_iterations = request.max_iterations or self._configured_max_iterations()
            test_commands = request.test_commands or self._discover_test_commands(repository)
            validation_commands = request.validation_commands
            self._validate_commands(test_commands + validation_commands, repository)
            initial_state = await self._git_snapshot(repository)
        except (PolicyViolation, CommandPolicyError, RuntimeError, OSError, ValueError) as exc:
            report.errors.append(str(exc))
            report.rolled_back = True
            self._job_lock.release()
            self._record_audit(owner_id, request_id, "failed", report)
            return report

        try:
            if initial_state["dirty"]:
                report.errors.append(
                    "Repository has pre-existing tracked changes; refusing to mix them with an assisted run."
                )
                return report
            if not test_commands:
                report.errors.append(
                    "No test command was supplied or safely discovered; test-driven validation is required."
                )
                return report

            # P0.3: Always isolate untrusted edits inside temporary staging (never mutate live repo directly!)
            staging_dir = await asyncio.to_thread(create_isolated_staging, repository)
            before_fs = await asyncio.to_thread(snapshot_filesystem, staging_dir, include_git_metadata=True)
            deadline = time.monotonic() + (request.timeout_seconds or DEFAULT_OVERALL_TIMEOUT)
            failure_context = ""
            final_fs_diff: dict[str, list[str]] = {"created": [], "modified": [], "deleted": []}

            for iteration in range(1, max_iterations + 1):
                if time.monotonic() >= deadline:
                    report.status = "failed"
                    report.errors.append("Self-improvement execution exceeded overall timeout budget.")
                    break

                report.iterations = iteration
                prompt = self._build_openhands_prompt(
                    task=request.task,
                    repository=staging_dir,
                    iteration=iteration,
                    max_iterations=max_iterations,
                    failure_context=failure_context,
                )
                try:
                    agent_result = await asyncio.wait_for(
                        self._openhands_runner(
                            {
                                "prompt": prompt,
                                "workspace": str(staging_dir),
                                "context": {
                                    "mode": request.mode,
                                    "iteration": iteration,
                                    "max_iterations": max_iterations,
                                    "initial_git_head": initial_state["head"],
                                    "isolated_staging": True,
                                },
                                "artifacts": [],
                                "previous_results": {},
                            }
                        ),
                        timeout=min(300.0, max(5.0, deadline - time.monotonic())),
                    )
                except asyncio.TimeoutError:
                    failure_context = "OpenHands exceeded iteration timeout."
                    report.errors.append(f"OpenHands iteration {iteration}: {failure_context}")
                    continue
                except Exception as exc:
                    report.status = "failed"
                    report.errors.append(f"OpenHands iteration {iteration} raised: {exc}")
                    break

                if not self._service_succeeded(agent_result):
                    failure_context = self._service_error(agent_result)
                    report.errors.append(f"OpenHands iteration {iteration}: {failure_context}")
                    continue

                # Check BOTH full staging filesystem snapshot AND git changed files BEFORE running tests!
                after_fs = await asyncio.to_thread(snapshot_filesystem, staging_dir, include_git_metadata=True)
                fs_diff = diff_filesystem_snapshots(before_fs, after_fs)
                final_fs_diff = fs_diff
                fs_changed = fs_diff["created"] + fs_diff["modified"] + fs_diff["deleted"]
                try:
                    git_changed = await self._changed_files(repository)
                except Exception:
                    git_changed = []
                files_changed = sorted(set(git_changed + fs_changed))
                policy_errors = self._validate_changed_paths(files_changed)

                if policy_errors:
                    report.errors.extend(policy_errors)
                    report.files_changed = files_changed
                    report.status = "failed"
                    report.validation = False
                    report.rolled_back = True
                    break

                test_results = await self._run_commands(test_commands, staging_dir)
                report.tests.executed.extend(result.command for result in test_results)
                report.tests.passed = bool(test_results) and all(result.passed for result in test_results)

                staged_diff = compute_reproducible_diff(repository, staging_dir, fs_changed)
                try:
                    git_diff = await self._git_diff(repository)
                except Exception:
                    git_diff = ""
                diff = staged_diff if staged_diff.strip() else git_diff

                validation_results: list[CommandResult] = []
                if report.tests.passed:
                    validation_results = await self._run_commands(validation_commands, staging_dir)

                validation_passed = (
                    bool(diff.strip())
                    and not policy_errors
                    and all(result.passed for result in validation_results)
                )
                report.validation = report.tests.passed and validation_passed
                report.files_changed = files_changed
                report.git_diff = diff

                if report.validation:
                    if fs_changed:
                        promote_staged_changes(repository, staging_dir, final_fs_diff)
                    report.status = "completed"
                    break

                current_errors = (
                    self._failures(test_results, "test")
                    + self._failures(validation_results, "validation")
                )
                if not diff.strip():
                    current_errors.append("OpenHands produced no source-code diff.")
                report.errors.extend(current_errors)
                failure_context = "\n\n".join(current_errors)[-MAX_OUTPUT_CHARS:]
            else:
                report.status = "incomplete"

            if report.status == "completed" and not (report.tests.passed and report.validation):
                report.status = "failed"

            if report.status != "completed" and request.rollback_on_failure:
                # Staging directory is discarded in finally -> atomic zero-residue rollback of live repo
                report.rolled_back = True
            return report
        finally:
            if staging_dir and staging_dir.parent.exists():
                shutil.rmtree(staging_dir.parent, ignore_errors=True)
            self._job_lock.release()
            self._record_audit(owner_id, request_id, report.status, report)

    def _resolve_repository(self, requested: str | None, *, require_git: bool = True) -> Path:
        root = (self._repository_root or Path(__file__).resolve().parents[3]).resolve()
        repository = Path(requested).expanduser().resolve() if requested else root
        if repository != root:
            raise PolicyViolation(f"ASSISTED mode only permits the AI-OS repository: {root}")
        if require_git and not (repository / ".git").is_dir():
            raise PolicyViolation(f"Not a Git repository: {repository}")
        return repository

    @staticmethod
    def _configured_max_iterations() -> int:
        raw = os.getenv("MAX_ITERATIONS", str(DEFAULT_MAX_ITERATIONS))
        try:
            value = int(raw)
        except ValueError as exc:
            raise PolicyViolation("MAX_ITERATIONS must be an integer") from exc
        if not 1 <= value <= 10:
            raise PolicyViolation("MAX_ITERATIONS must be between 1 and 10")
        return value

    @staticmethod
    def _discover_test_commands(repository: Path) -> list[list[str]]:
        commands: list[list[str]] = []
        if (repository / "gateway" / "tests").is_dir():
            commands.append(["python", "-m", "pytest", "gateway/tests"])
        return commands

    @staticmethod
    def _validate_commands(commands: list[list[str]], repository: Path | None = None) -> None:
        base = repository or Path(__file__).resolve().parents[3]
        for command in commands:
            try:
                validate_allowlisted_test_command(command, base)
            except CommandPolicyError as exc:
                raise PolicyViolation(str(exc)) from exc

    async def _git_snapshot(self, repository: Path) -> dict[str, str | bool]:
        head = await self._git(repository, "rev-parse", "HEAD")
        status = await self._git(repository, "status", "--porcelain=v1", "--untracked-files=no")
        return {"head": head.strip(), "status": status, "dirty": bool(status.strip())}

    async def _git_diff(self, repository: Path) -> str:
        tracked = await self._git(repository, "diff", "--no-ext-diff", "--binary", "HEAD", "--")
        untracked = await self._git(repository, "ls-files", "--others", "--exclude-standard")
        chunks = [tracked]
        for relative in untracked.splitlines():
            if self._validate_changed_paths([relative]):
                continue
            null_dev = "NUL" if os.name == "nt" else "/dev/null"
            result = await self._execute_git_command(
                ["git", "diff", "--no-index", "--binary", "--", null_dev, relative],
                repository,
                DEFAULT_COMMAND_TIMEOUT,
            )
            if result.returncode not in (0, 1):
                raise RuntimeError(f"Unable to inspect untracked file {relative}: {result.output}")
            chunks.append(result.output)
        return "".join(chunks)

    async def _changed_files(self, repository: Path) -> list[str]:
        output = await self._git(repository, "status", "--porcelain=v1", "--untracked-files=all")
        files: list[str] = []
        for line in output.splitlines():
            path = line[3:]
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.append(path.strip('"').replace("\\", "/"))
        return sorted(set(files))

    async def _rollback_git_repository(self, repository: Path, created_files: list[str]) -> None:
        try:
            await self._execute_git_command(["git", "checkout", "--", "."], repository, 30.0)
        except Exception as exc:
            logger.warning(f"Rollback git checkout failed: {exc}")
        for rel in created_files:
            if is_protected_relative_path(rel):
                # Do not blindly delete existing .git metadata, only remove newly created rogue files
                target = (repository / rel).resolve()
                if target.is_relative_to(repository.resolve()) and target.is_file():
                    try:
                        target.unlink()
                    except OSError:
                        pass

    @staticmethod
    def _validate_changed_paths(files: list[str]) -> list[str]:
        errors = []
        for path in files:
            if is_protected_relative_path(path):
                errors.append(f"Protected path was modified: {path}")
        return errors

    async def _git(self, repository: Path, *arguments: str) -> str:
        result = await self._execute_git_command(
            ["git", *arguments], repository, DEFAULT_COMMAND_TIMEOUT
        )
        if not result.passed:
            raise RuntimeError(f"Git command failed ({result.command}): {result.output}")
        return result.output

    async def _run_commands(self, commands: list[list[str]], repository: Path) -> list[CommandResult]:
        results = []
        for command in commands:
            result = await self._command_executor(command, repository, DEFAULT_COMMAND_TIMEOUT)
            results.append(result)
            if not result.passed:
                break
        return results

    @staticmethod
    def _execute_command_sync(command: list[str], cwd: Path, timeout: float) -> CommandResult:
        res = run_allowlisted_subprocess(
            command,
            cwd=cwd,
            timeout=timeout,
            extra_env={"AI_OS_ASSISTED": "1"},
        )
        return CommandResult(res.command, res.returncode, res.output, res.timed_out)

    @staticmethod
    async def _execute_command(command: list[str], cwd: Path, timeout: float) -> CommandResult:
        return await asyncio.to_thread(SelfImprovementEngine._execute_command_sync, command, cwd, timeout)

    @staticmethod
    async def _execute_git_command(command: list[str], cwd: Path, timeout: float) -> CommandResult:
        def _run() -> CommandResult:
            res = run_allowlisted_subprocess(command, cwd=cwd, timeout=timeout, allow_internal_git=True)
            return CommandResult(res.command, res.returncode, res.output, res.timed_out)

        return await asyncio.to_thread(_run)

    @staticmethod
    def _project_environment(repository: Path) -> dict[str, str]:
        return scrubbed_environment(
            repository,
            extra={"AI_OS_ASSISTED": "1", "AI_OS_REPOSITORY": str(repository)},
        )

    @staticmethod
    async def _dispatch_openhands(payload: dict) -> dict:
        return await dispatcher.dispatch(
            "openhands",
            payload,
            timeout=300.0,
            owner_id=str(payload.get("owner_id") or "self_improvement"),
        )

    @staticmethod
    def _service_succeeded(result: dict) -> bool:
        if not result.get("success"):
            return False
        data = result.get("data")
        return not isinstance(data, dict) or data.get("status") != "failed"

    @staticmethod
    def _service_error(result: dict) -> str:
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        return str(
            data.get("message")
            or result.get("message")
            or data.get("error")
            or result.get("error")
            or "unknown OpenHands failure"
        )

    @staticmethod
    def _failures(results: list[CommandResult], phase: str) -> list[str]:
        return [
            f"{phase} failed ({result.command}):\n{result.output}"
            for result in results
            if not result.passed
        ]

    @staticmethod
    def _build_openhands_prompt(
        task: str,
        repository: Path,
        iteration: int,
        max_iterations: int,
        failure_context: str,
    ) -> str:
        repair = (
            f"\nPrevious test or validation failures to diagnose and repair:\n{failure_context}\n"
            if failure_context
            else ""
        )
        return f"""You are the primary software-engineering executor in a bounded ASSISTED run.
Repository: {repository}
Task: {task}
Iteration: {iteration}/{max_iterations}

Inspect the repository, form a concise plan, and implement the smallest correct change with tests. Do not modify .git, .env, .ssh, .aws, or .github/workflows. Remain strictly inside the repository. The orchestration engine owns test execution, diff validation, and completion.
{repair}"""

    def _record_audit(
        self,
        owner_id: str,
        request_id: str | None,
        outcome: str,
        report: SelfImprovementReport,
    ) -> None:
        try:
            self._db.record_audit(
                event_type="self_improvement",
                outcome=outcome,
                owner_id=owner_id,
                request_id=request_id,
                resource="repository",
                details={
                    "task": report.task[:200],
                    "iterations": report.iterations,
                    "files_changed": report.files_changed,
                    "rolled_back": report.rolled_back,
                    "errors": report.errors[:5],
                },
            )
        except Exception as exc:
            logger.debug(f"Failed to record self-improvement audit entry: {exc}")


self_improvement_engine = SelfImprovementEngine()
