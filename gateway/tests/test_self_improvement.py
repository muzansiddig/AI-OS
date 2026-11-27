import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.schemas.self_improvement import SelfImprovementRequest
from app.services.self_improvement import (
    CommandResult,
    PolicyViolation,
    SelfImprovementEngine,
)


class SelfImprovementEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repository = Path(__file__).resolve().parents[2]

    async def test_completes_only_after_tests_and_validation_pass(self):
        openhands = AsyncMock(return_value={"success": True, "data": {"status": "completed"}})
        executor = AsyncMock(return_value=CommandResult("python -m unittest", 0, "OK"))
        engine = SelfImprovementEngine(openhands, executor)

        with (
            patch.object(engine, "_resolve_repository", return_value=self.repository),
            patch.object(engine, "_git_snapshot", AsyncMock(return_value={"head": "abc", "dirty": False})),
            patch.object(engine, "_git_diff", AsyncMock(return_value="diff --git a/a.py b/a.py\n")),
            patch.object(engine, "_changed_files", AsyncMock(return_value=["a.py"])),
        ):
            report = await engine.execute(
                SelfImprovementRequest(
                    task="fix it",
                    test_commands=[["python", "-m", "unittest"]],
                    validation_commands=[["python", "-m", "compileall", "gateway"]],
                )
            )

        self.assertEqual(report.status, "completed")
        self.assertEqual(report.iterations, 1)
        self.assertTrue(report.tests.passed)
        self.assertTrue(report.validation)
        self.assertNotIn("success", report.model_dump())

    async def test_failed_tests_trigger_bounded_repairs_then_incomplete(self):
        openhands = AsyncMock(return_value={"success": True, "data": {"status": "completed"}})
        executor = AsyncMock(return_value=CommandResult("python -m unittest", 1, "failure"))
        engine = SelfImprovementEngine(openhands, executor)

        with (
            patch.object(engine, "_resolve_repository", return_value=self.repository),
            patch.object(engine, "_git_snapshot", AsyncMock(return_value={"head": "abc", "dirty": False})),
            patch.object(engine, "_git_diff", AsyncMock(return_value="diff")),
            patch.object(engine, "_changed_files", AsyncMock(return_value=["a.py"])),
        ):
            report = await engine.execute(
                SelfImprovementRequest(
                    task="fix it",
                    test_commands=[["python", "-m", "unittest"]],
                    max_iterations=2,
                )
            )

        self.assertEqual(report.status, "incomplete")
        self.assertEqual(report.iterations, 2)
        self.assertFalse(report.tests.passed)
        self.assertFalse(report.validation)
        self.assertEqual(openhands.await_count, 2)

    async def test_protected_change_fails_without_another_iteration(self):
        openhands = AsyncMock(return_value={"success": True, "data": {"status": "completed"}})
        executor = AsyncMock(return_value=CommandResult("python -m unittest", 0, "OK"))
        engine = SelfImprovementEngine(openhands, executor)

        with (
            patch.object(engine, "_resolve_repository", return_value=self.repository),
            patch.object(engine, "_git_snapshot", AsyncMock(return_value={"head": "abc", "dirty": False})),
            patch.object(engine, "_git_diff", AsyncMock(return_value="diff")),
            patch.object(engine, "_changed_files", AsyncMock(return_value=[".env"])),
        ):
            report = await engine.execute(
                SelfImprovementRequest(
                    task="fix it",
                    test_commands=[["python", "-m", "unittest"]],
                )
            )

        self.assertEqual(report.status, "failed")
        self.assertFalse(report.validation)
        self.assertEqual(openhands.await_count, 1)
        self.assertTrue(any("Protected path" in error for error in report.errors))

    async def test_dirty_tracked_repository_is_rejected_before_openhands(self):
        openhands = AsyncMock()
        engine = SelfImprovementEngine(openhands, AsyncMock())

        with (
            patch.object(engine, "_resolve_repository", return_value=self.repository),
            patch.object(engine, "_git_snapshot", AsyncMock(return_value={"head": "abc", "dirty": True})),
        ):
            report = await engine.execute(
                SelfImprovementRequest(
                    task="fix it",
                    test_commands=[["python", "-m", "unittest"]],
                )
            )

        self.assertEqual(report.status, "failed")
        self.assertEqual(report.iterations, 0)
        openhands.assert_not_awaited()

    async def test_git_diff_does_not_read_untracked_protected_files(self):
        engine = SelfImprovementEngine()
        with (
            patch.object(
                engine,
                "_git",
                AsyncMock(side_effect=["tracked diff", ".env\nsafe.py\n"]),
            ),
            patch.object(
                engine,
                "_execute_git_command",
                AsyncMock(return_value=CommandResult("git diff", 1, "safe diff")),
            ) as execute,
        ):
            diff = await engine._git_diff(self.repository)

        self.assertEqual(diff, "tracked diffsafe diff")
        self.assertEqual(execute.await_count, 1)
        self.assertEqual(execute.await_args.args[0][-1], "safe.py")

    def test_test_environment_does_not_expose_credentials(self):
        with patch.dict(
            "os.environ",
            {"PATH": "safe", "HOME": "home", "GITHUB_TOKEN": "secret", "API_KEY": "secret"},
            clear=True,
        ):
            environment = SelfImprovementEngine._project_environment(self.repository)

        self.assertEqual(environment["PATH"], "safe")
        self.assertNotIn("GITHUB_TOKEN", environment)
        self.assertNotIn("API_KEY", environment)
        self.assertEqual(environment["AI_OS_ASSISTED"], "1")

    def test_denies_shells_git_python_c_and_parent_traversal(self):
        for command in (
            ["git", "push"],
            ["powershell", "x"],
            ["python", "-c", "import os"],
            ["python", "-m", "pytest", "../outside.py"],
        ):
            with self.subTest(command=command), self.assertRaises(PolicyViolation):
                SelfImprovementEngine._validate_commands([command], self.repository)


if __name__ == "__main__":
    unittest.main()
