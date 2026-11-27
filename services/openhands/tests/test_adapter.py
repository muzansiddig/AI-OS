"""Unit tests for the hardened OpenHands adapter (works even when optional SDK is absent)."""

import os
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.adapter import OpenHandsAdapter
from services.common.service_runtime import ServiceExecutionError, ServiceRuntimeGuard


class OpenHandsAdapterTests(unittest.TestCase):
    def _make_adapter(self) -> OpenHandsAdapter:
        adapter = OpenHandsAdapter.__new__(OpenHandsAdapter)
        adapter.llm = MagicMock()
        adapter.model = "test-model"
        adapter.ollama_base_url = "http://127.0.0.1:11434"
        adapter.sdk_available = True
        adapter.guard = ServiceRuntimeGuard(
            service_name="openhands",
            default_workspace=Path(__file__).resolve().parents[3] / "workspace" / "projects",
            max_concurrency=1,
        )
        return adapter

    def test_max_iterations_is_bounded(self):
        with patch.dict(os.environ, {"OPENHANDS_MAX_ITERATIONS": "999"}):
            self.assertEqual(OpenHandsAdapter._max_iterations(), 100)
        with patch.dict(os.environ, {"OPENHANDS_MAX_ITERATIONS": "0"}):
            self.assertEqual(OpenHandsAdapter._max_iterations(), 1)

    def test_chat_enables_only_file_editor_by_default_and_assisted(self):
        adapter = self._make_adapter()
        conversation = MagicMock()

        with (
            patch("app.adapter.Agent") as agent_class,
            patch("app.adapter.Conversation", return_value=conversation) as conversation_class,
            patch("app.adapter.Tool", side_effect=lambda name: {"name": name}),
            patch.object(OpenHandsAdapter, "_max_iterations", return_value=7),
        ):
            result = adapter.chat(
                "edit code",
                context={"mode": "ASSISTED"},
                workspace="projects",
            )

        tool_names = [tool["name"] for tool in agent_class.call_args.kwargs["tools"]]
        self.assertEqual(tool_names, ["FileEditorTool"])
        self.assertEqual(conversation_class.call_args.kwargs["max_iteration_per_run"], 7)
        conversation.send_message.assert_called_once_with("edit code")
        conversation.run.assert_called_once_with()
        self.assertTrue(result["success"])

    def test_workspace_escape_is_blocked(self):
        adapter = self._make_adapter()
        with self.assertRaises(ServiceExecutionError) as ctx:
            adapter.chat("edit outside", workspace="C:/Windows/System32")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.error_code, "workspace_violation")


if __name__ == "__main__":
    unittest.main()
