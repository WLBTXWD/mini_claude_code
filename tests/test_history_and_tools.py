import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from history.store import HistoryStore
from state.session import SessionState
from tools.base import ToolUseContext
from tools.orchestrator import ToolOrchestrator
from tools.task_tool import TaskInput, TaskTool


class HistoryStoreCharacterizationTests(unittest.TestCase):
    def test_round_trip_rebuilds_user_assistant_tool_sequence(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(root)
            history.write_user_message("inspect", "session-1")
            assistant_entries = history.write_assistant_blocks(
                message_id="message-1",
                model="deepseek-v4-flash",
                content_blocks=[
                    {"type": "text", "text": "reading"},
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "Read",
                        "input": {"file_path": "app.py"},
                    },
                ],
                usage={"input_tokens": 1, "output_tokens": 1},
                stop_reason="tool_calls",
                session_id="session-1",
            )
            history.write_tool_result(
                tool_use_id="call-1",
                result_content="file contents",
                assistant_uuid=assistant_entries[-1].uuid,
                session_id="session-1",
            )
            history.write_assistant_blocks(
                message_id="message-2",
                model="deepseek-v4-flash",
                content_blocks=[{"type": "text", "text": "done"}],
                usage={"input_tokens": 1, "output_tokens": 1},
                stop_reason="end_turn",
                session_id="session-1",
            )
            history.flush("session-1")

            messages = history.get_messages_for_model("session-1")

            self.assertEqual(messages[0], {"role": "user", "content": "inspect"})
            self.assertEqual(messages[1]["role"], "assistant")
            self.assertEqual(messages[1]["content"], "reading")
            self.assertEqual(
                json.loads(messages[1]["tool_calls"][0]["function"]["arguments"]),
                {"file_path": "app.py"},
            )
            self.assertEqual(messages[2], {
                "role": "tool",
                "tool_call_id": "call-1",
                "content": "file contents",
            })
            self.assertEqual(messages[3], {"role": "assistant", "content": "done"})
            history.dispose()

    def test_init_tail_continues_existing_parent_chain(self):
        with tempfile.TemporaryDirectory() as root:
            first = HistoryStore(root)
            initial = first.write_user_message("first", "session-1")
            first.flush("session-1")
            first.dispose()

            resumed = HistoryStore(root)
            resumed.init_tail("session-1")
            next_entry = resumed.write_user_message("second", "session-1")
            resumed.flush("session-1")

            self.assertEqual(next_entry.parent_uuid, initial.uuid)
            self.assertEqual(
                resumed.get_messages_for_model("session-1"),
                [
                    {"role": "user", "content": "first"},
                    {"role": "user", "content": "second"},
                ],
            )
            resumed.dispose()

    def test_subagent_history_writes_to_sidechain_file(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(root, subagent_id="agent-1")
            history.write_user_message("subtask", "parent-session")
            history.flush("parent-session")

            sidechain = Path(
                root,
                ".mini_claude_code",
                "subagents",
                "agent-agent-1.jsonl",
            )
            self.assertTrue(sidechain.is_file())
            self.assertFalse(Path(root, ".mini_claude_code", "parent-session.jsonl").exists())
            history.dispose()


class ToolOrchestratorCharacterizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_tool_returns_correlated_error_message(self):
        orchestrator = ToolOrchestrator()
        context = ToolUseContext(session_id="test", cwd=".")

        updates = [
            update async for update in orchestrator.run_tools(
                [{"id": "call-1", "name": "MissingTool", "input": {}}],
                context,
            )
        ]

        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].message["role"], "tool")
        self.assertEqual(updates[0].message["tool_call_id"], "call-1")
        self.assertIn("Tool not found", updates[0].message["content"])

    async def test_task_tool_uses_session_from_explicit_tool_context(self):
        session = SessionState(session_id="runtime-session", cwd=".")
        context = ToolUseContext(
            session_id=session.session_id,
            cwd=".",
            llm_client=object(),
            session=session,
        )
        runner = mock.MagicMock()
        runner.run = mock.AsyncMock(return_value=("done", {}, 0))

        with mock.patch("agents.runner.SubAgentRunner", return_value=runner) as factory:
            result = await TaskTool().call(
                TaskInput(
                    description="check session flow",
                    prompt="inspect the runtime session",
                ),
                context,
            )

        self.assertFalse(result.is_error)
        self.assertIs(factory.call_args.kwargs["session"], session)


if __name__ == "__main__":
    unittest.main()
