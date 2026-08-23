"""Controlled orchestration for AI-OS source-code improvement.

OpenHands edits the code; this module owns policy, iteration, tests, validation,
and reporting. It intentionally offers no push, credential, or system-management
operations.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from app.schemas.self_improvement import SelfImprovementReport, SelfImprovementRequest
from app.services.dispatcher import dispatcher

DEFAULT_MAX_ITERATIONS = 5
DEFAULT_COMMAND_TIMEOUT = 300.0
MAX_OUTPUT_CHARS = 20_000

# Changes to these paths are never accepted in assisted mode. Prefix matching
# also covers nested files such as .git/config and .github/workflows/build.yml.
PROTECTED_PATHS = (
    ".git",
    ".env",
    ".github/workflows",
    ".ssh",
    ".aws",
)

# Commands are argv lists (never shell strings). The deny list is a second
# boundary in addition to shell=False, repository cwd, and a hard timeout.
DENIED_EXECUTABLES = {
    "bash",
    "cmd",
    "curl",
    "del",
    "erase",
    "format",
    "git",
    "mkfs",
    "powershell",
    "pwsh",
    "rd",
    "reg",
    "rm",
    "rmdir",
    "scp",
    "shutdown",
    "ssh",
    "sudo",
    "wget",
}

Executor = Callable[[list[str], Path, float], Awaitable["CommandResult"]]
OpenHandsRunner = Callable[[dict], Awaitable[dict]]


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
    """Raised before execution when an assisted-mode boundary is crossed."""


class SelfImprovementEngine:
    def __init__(
        self,
        openhands_runner: OpenHandsRunner | None = None,
        command_executor: Executor | None = None,
    ) -> None:
        self._openhands_runner = openhands_runner or self._dispatch_openhands
        self._command_executor = command_executor or self._execute_command

    async def execute(self, request: SelfImprovementRequest) -> SelfImprovementReport:
        report = SelfImprovementReport(status="failed", task=request.task)

        try:
            repository = self._resolve_repository(request.repository)
            max_iterations = request.max_iterations or self._configured_max_iterations()
            test_commands = request.test_commands or self._discover_test_commands(repository)
            validation_commands = request.validation_commands
            self._validate_commands(test_commands + validation_commands)
            initial_state = await self._git_snapshot(repository)
        except (PolicyViolation, RuntimeError, OSError, ValueError) as exc:
            report.errors.append(str(exc))
            return report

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

        failure_context = ""
        for iteration in range(1, max_iterations + 1):
            report.iterations = iteration
            prompt = self._build_openhands_prompt(
                task=request.task,
                repository=repository,
                iteration=iteration,
                max_iterations=max_iterations,
                failure_context=failure_context,
            )
            try:
                agent_result = await asyncio.wait_for(
                    self._openhands_runner(
                        {
                            "prompt": prompt,
                            "workspace": str(repository),
                            "context": {
                                "mode": request.mode,
                                "iteration": iteration,
                                "max_iterations": max_iterations,
                                "initial_git_head": initial_state["head"],
                            },
                            "artifacts": [],
                            "previous_results": {},
                        }
                    ),
                    timeout=900.0,
                )
            except asyncio.TimeoutError:
                failure_context = "OpenHands exceeded the 900 second iteration timeout."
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

            test_results = await self._run_commands(test_commands, repository)
            report.tests.executed.extend(result.command for result in test_results)
            report.tests.passed = bool(test_results) and all(result.passed for result in test_results)

            diff = await self._git_diff(repository)
            files_changed = await self._changed_files(repository)
            policy_errors = self._validate_changed_paths(files_changed)

            validation_results: list[CommandResult] = []
            if report.tests.passed and not policy_errors:
                validation_results = await self._run_commands(validation_commands, repository)

            validation_passed = (
                bool(diff.strip())
                and not policy_errors
                and all(result.passed for result in validation_results)
            )
            report.validation = report.tests.passed and validation_passed

            if report.validation:
                report.status = "completed"
                break

            current_errors = list(policy_errors)
            current_errors.extend(self._failures(test_results, "test"))
            current_errors.extend(self._failures(validation_results, "validation"))
            if not diff.strip():
                current_errors.append("OpenHands produced no source-code diff.")
            report.errors.extend(current_errors)
            failure_context = "\n\n".join(current_errors)[-MAX_OUTPUT_CHARS:]

            # Protected changes are not repairable by another agent turn: stop
            # immediately and leave the diff observable for human reversal.
            if policy_errors:
                report.status = "failed"
                break
        else:
            report.status = "incomplete"

        try:
            report.files_changed = await self._changed_files(repository)
            report.git_diff = await self._git_diff(repository)
        except RuntimeError as exc:
            report.status = "failed"
            report.validation = False
            report.errors.append(str(exc))

        if report.status == "completed" and not (report.tests.passed and report.validation):
            report.status = "failed"
        return report

    def _resolve_repository(self, requested: str | None) -> Path:
        root = Path(__file__).resolve().parents[3]
        repository = Path(requested).expanduser() if requested else root
        repository = repository.resolve()
        if repository != root:
            raise PolicyViolation(f"ASSISTED mode only permits the AI-OS repository: {root}")
        if not (repository / ".git").is_dir():
            raise PolicyViolation(f"Not a Git repository: {repository}")
        return repository

    @staticmethod
    def _configured_max_iterations() -> int:
        raw = os.getenv("MAX_ITERATIONS", str(DEFAULT_MAX_ITERATIONS))
        try:
            value = int(raw)
        except ValueError as exc:
            raise PolicyViolation("MAX_ITERATIONS must be an integer") from exc
        if not 1 <= value <= 20:
            raise PolicyViolation("MAX_ITERATIONS must be between 1 and 20")
        return value

    @staticmethod
    def _discover_test_commands(repository: Path) -> list[list[str]]:
        commands: list[list[str]] = []
        gateway_python = repository / "gateway" / ".venv" / "Scripts" / "python.exe"
        if (repository / "gateway" / "tests").is_dir():
            commands.append([str(gateway_python if gateway_python.exists() else "python"), "-m", "unittest", "discover", "-s", "gateway/tests", "-t", "gateway"])
        return commands

    @staticmethod
    def _validate_commands(commands: list[list[str]]) -> None:
        for command in commands:
            executable = Path(command[0]).name.lower()
            if executable.endswith(".exe"):
                executable = executable[:-4]
            if executable in DENIED_EXECUTABLES:
                raise PolicyViolation(f"Command is not allowed in ASSISTED mode: {command[0]}")
            for argument in command[1:]:
                normalized = argument.replace("\\", "/").lower()
                if normalized.startswith("../") or "/../" in normalized:
                    raise PolicyViolation(f"Command may not escape the repository: {argument}")
                if any(token in normalized for token in (".git/", ".env", ".ssh", ".aws")):
                    raise PolicyViolation(f"Command references a protected path: {argument}")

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
                # Report the path violation without reading protected content
                # (which may contain credentials) into the execution report.
                continue
            result = await self._execute_command(
                ["git", "diff", "--no-index", "--binary", "--", "NUL", relative],
                repository,
                DEFAULT_COMMAND_TIMEOUT,
            )
            if result.returncode not in (0, 1):
                raise RuntimeError(f"Unable to inspect untracked file {relative}: {result.output}")
            chunks.append(result.output)
        return "".join(chunks)

    async def _changed_files(self, repository: Path) -> list[str]:
        output = await self._git(
            repository, "status", "--porcelain=v1", "--untracked-files=all"
        )
        files: list[str] = []
        for line in output.splitlines():
            path = line[3:]
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            files.append(path.strip('"').replace("\\", "/"))
        return sorted(set(files))

    @staticmethod
    def _validate_changed_paths(files: list[str]) -> list[str]:
        errors = []
        for path in files:
            normalized = path.lower().strip("/")
            if any(normalized == item or normalized.startswith(f"{item}/") for item in PROTECTED_PATHS):
                errors.append(f"Protected path was modified: {path}")
        return errors

    async def _git(self, repository: Path, *arguments: str) -> str:
        result = await self._execute_command(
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
    async def _execute_command(command: list[str], cwd: Path, timeout: float) -> CommandResult:
        display = subprocess.list2cmdline(command)

        def run() -> CommandResult:
            try:
                completed = subprocess.run(
                    command,
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                    shell=False,
                    env=SelfImprovementEngine._project_environment(cwd),
                )
                output = (completed.stdout + completed.stderr)[-MAX_OUTPUT_CHARS:]
                return CommandResult(display, completed.returncode, output)
            except subprocess.TimeoutExpired as exc:
                stdout = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
                stderr = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
                return CommandResult(display, 124, (stdout + stderr)[-MAX_OUTPUT_CHARS:], True)

        return await asyncio.to_thread(run)

    @staticmethod
    def _project_environment(repository: Path) -> dict[str, str]:
        """Return a minimal environment without credential-like variables."""
        allowed = {
            "COMSPEC",
            "HOME",
            "LANG",
            "LOCALAPPDATA",
            "NUMBER_OF_PROCESSORS",
            "OS",
            "PATH",
            "PATHEXT",
            "PROCESSOR_ARCHITECTURE",
            "PROGRAMDATA",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "SYSTEMDRIVE",
            "SYSTEMROOT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "WINDIR",
        }
        environment = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        environment["AI_OS_ASSISTED"] = "1"
        environment["AI_OS_REPOSITORY"] = str(repository)
        return environment

    @staticmethod
    async def _dispatch_openhands(payload: dict) -> dict:
        return await dispatcher.dispatch("openhands", payload, timeout=900.0)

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

Inspect the repository, analyze the problem, form a concise implementation plan, and implement the smallest correct change. Add or update relevant tests. Do not run git push, alter credentials or secrets, modify system configuration, delete the repository, or perform destructive operations. Do not modify .git, .env, .ssh, .aws, or .github/workflows. Remain inside the repository. The orchestration engine—not you—will run authoritative tests, validate the diff, and decide completion.
{repair}"""


self_improvement_engine = SelfImprovementEngine()
