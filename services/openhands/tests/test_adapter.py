import os
import unittest
from unittest.mock import MagicMock, patch


class OpenHandsAdapterTests(unittest.TestCase):
    def test_max_iterations_is_bounded(self):
        # Import inside the test so the suite remains explicit about the heavy SDK.
        from app.adapter import OpenHandsAdapter

        with patch.dict(os.environ, {"OPENHANDS_MAX_ITERATIONS": "999"}):
            self.assertEqual(OpenHandsAdapter._max_iterations(), 100)
        with patch.dict(os.environ, {"OPENHANDS_MAX_ITERATIONS": "0"}):
            self.assertEqual(OpenHandsAdapter._max_iterations(), 1)

    def test_chat_enables_bounded_assisted_editing(self):
        from app.adapter import OpenHandsAdapter

        adapter = OpenHandsAdapter.__new__(OpenHandsAdapter)
        adapter.llm = MagicMock()
        adapter.model = "test-model"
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
                workspace="workspace/project",
            )

        tool_names = [tool["name"] for tool in agent_class.call_args.kwargs["tools"]]
        self.assertEqual(tool_names, ["FileEditorTool"])
        self.assertEqual(conversation_class.call_args.kwargs["max_iteration_per_run"], 7)
        conversation.send_message.assert_called_once_with("edit code")
        conversation.run.assert_called_once_with()
        self.assertTrue(result["success"])


if __name__ == "__main__":
    unittest.main()
