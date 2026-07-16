import json
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pydantic import BaseModel, Field

from history.store import HistoryStore
from observability import LocalTracer
from state.session import SessionState
from tools.base import Tool, ToolResult, ToolUseContext
from tools.orchestrator import ToolOrchestrator
from tools.permissions import PermissionPolicy
from tools.registry import ToolRegistry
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

    def test_interleaved_sessions_keep_independent_parent_tails(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(root)
            first_a = history.write_user_message("a1", "session-a")
            first_b = history.write_user_message("b1", "session-b")
            second_a = history.write_user_message("a2", "session-a")

            self.assertEqual(second_a.parent_uuid, first_a.uuid)
            self.assertIsNone(first_b.parent_uuid)
            history.dispose()

    def test_compact_boundary_survives_store_restart_and_prunes_old_chain(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(root)
            history.write_user_message("old user context", "session-1")
            history.write_compact_boundary(
                [{"role": "user", "content": "compact summary"}],
                "session-1",
            )
            history.write_assistant_blocks(
                message_id="after-compact",
                model="deepseek-v4-flash",
                content_blocks=[{"type": "text", "text": "continued"}],
                usage={},
                stop_reason="end_turn",
                session_id="session-1",
            )
            history.dispose()

            resumed = HistoryStore(root)
            self.assertEqual(
                resumed.get_messages_for_model("session-1"),
                [
                    {"role": "user", "content": "compact summary"},
                    {"role": "assistant", "content": "continued"},
                ],
            )
            resumed.dispose()


class ProbeInput(BaseModel):
    label: str
    delay: float = Field(default=0.0, ge=0.0)


class ProbeTool(Tool):
    def __init__(self, name: str, calls: list[str], *, safe: bool, read_only: bool):
        super().__init__(name, f"{name} probe", ProbeInput)
        self.calls = calls
        self.safe = safe
        self.read_only = read_only

    def is_concurrent_safe(self, parsed_input: ProbeInput) -> bool:
        return self.safe

    def is_read_only(self, parsed_input: ProbeInput) -> bool:
        return self.read_only

    async def call(self, input_data: ProbeInput, context: ToolUseContext) -> ToolResult:
        await asyncio.sleep(input_data.delay)
        self.calls.append(input_data.label)
        return ToolResult(output=input_data.label)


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

    async def test_concurrent_safe_tools_yield_in_completion_order(self):
        calls: list[str] = []
        registry = ToolRegistry([
            ProbeTool("Slow", calls, safe=True, read_only=True),
            ProbeTool("Fast", calls, safe=True, read_only=True),
        ])
        orchestrator = ToolOrchestrator(registry)

        with tempfile.TemporaryDirectory() as root:
            tracer = LocalTracer(root, "test")
            with tracer.span("query") as query_span:
                updates = [
                    update async for update in orchestrator.run_tools(
                        [
                            {"id": "slow-id", "name": "Slow", "input": {"label": "slow", "delay": 0.03}},
                            {"id": "fast-id", "name": "Fast", "input": {"label": "fast", "delay": 0.001}},
                        ],
                        ToolUseContext(session_id="test", cwd=".", tracer=tracer),
                    )
                ]
            trace_events = [
                json.loads(line)
                for line in tracer.path.read_text(encoding="utf-8").splitlines()
            ]
            tool_starts = [
                event for event in trace_events
                if event["event"] == "tool" and event["kind"] == "span_start"
            ]
            self.assertEqual(len({event["span_id"] for event in tool_starts}), 2)
            self.assertTrue(all(
                event["parent_span_id"] == query_span.span_id
                for event in tool_starts
            ))
            tracer.close()

        self.assertEqual([u.message["tool_call_id"] for u in updates], ["fast-id", "slow-id"])
        self.assertEqual(calls, ["fast", "slow"])

    async def test_permission_denial_is_correlated_and_does_not_call_tool(self):
        calls: list[str] = []
        registry = ToolRegistry([
            ProbeTool("WriteProbe", calls, safe=False, read_only=False),
        ])
        orchestrator = ToolOrchestrator(
            registry,
            PermissionPolicy(read_only=True),
        )

        updates = [
            update async for update in orchestrator.run_tools(
                [{"id": "write-id", "name": "WriteProbe", "input": {"label": "write"}}],
                ToolUseContext(session_id="test", cwd="."),
            )
        ]

        self.assertEqual(calls, [])
        self.assertEqual(updates[0].message["tool_call_id"], "write-id")
        self.assertIn("Read-only mode denied", updates[0].message["content"])

    async def test_explicit_deny_overrides_allow_list(self):
        calls: list[str] = []
        registry = ToolRegistry([
            ProbeTool("ReadProbe", calls, safe=True, read_only=True),
        ])
        orchestrator = ToolOrchestrator(
            registry,
            PermissionPolicy(
                allow_tools={"ReadProbe"},
                deny_tools={"ReadProbe"},
            ),
        )

        updates = [
            update async for update in orchestrator.run_tools(
                [{"id": "read-id", "name": "ReadProbe", "input": {"label": "read"}}],
                ToolUseContext(session_id="test", cwd="."),
            )
        ]

        self.assertEqual(calls, [])
        self.assertEqual(updates[0].message["tool_call_id"], "read-id")
        self.assertIn("Permission denied", updates[0].message["content"])

    async def test_registry_rejects_duplicate_names(self):
        calls: list[str] = []
        with self.assertRaisesRegex(ValueError, "duplicate tool name"):
            ToolRegistry([
                ProbeTool("Same", calls, safe=False, read_only=False),
                ProbeTool("Same", calls, safe=False, read_only=False),
            ])


if __name__ == "__main__":
    unittest.main()
