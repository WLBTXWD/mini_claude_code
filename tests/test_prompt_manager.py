import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from core.agent import AgentLoop
from core.prompt_manager import PromptContext, PromptManager
from history.store import HistoryStore
from state.session import SessionState


class PromptManagerTests(unittest.TestCase):
    def make_session(self, root: str):
        return SimpleNamespace(
            cwd=root,
            project_root=root,
            model="test-model",
            session_id="test-session",
            max_turns=5,
            auto_compact_enabled=False,
        )

    def test_from_session_builds_system_prompt_with_environment(self):
        with mock.patch.dict("os.environ", {"MINI_CLAUDE_CODE_LANGUAGE": ""}):
            with tempfile.TemporaryDirectory() as root:
                manager = PromptManager.from_session(self.make_session(root))

        self.assertIn("Mini Claude Code", manager.system_prompt)
        self.assertIn("__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__", manager.system_prompt)
        self.assertIn("# Session-specific guidance", manager.system_prompt)
        self.assertIn("# Environment", manager.system_prompt)
        self.assertIn("Working directory", manager.system_prompt)
        self.assertIn("test-model", manager.system_prompt)
        self.assertIn("platform", manager.system_prompt)
        self.assertNotIn("# Language", manager.system_prompt)

    def test_language_preference_is_included_when_configured(self):
        with mock.patch.dict("os.environ", {"MINI_CLAUDE_CODE_LANGUAGE": "Chinese"}):
            with tempfile.TemporaryDirectory() as root:
                manager = PromptManager.from_session(self.make_session(root))

        self.assertIn("# Language", manager.system_prompt)
        self.assertIn("Respond in Chinese", manager.system_prompt)

    def test_system_context_is_not_included_in_system_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            manager = PromptManager(PromptContext(
                system_prompt="STATIC SYSTEM PROMPT",
                user_context={},
                system_context={"git_status": "(clean)", "recent_commits": "abc123 init"},
            ))

        self.assertNotIn("git_status", manager.system_prompt)
        self.assertNotIn("recent_commits", manager.system_prompt)

    def test_prepend_request_context_includes_user_and_system_context(self):
        manager = PromptManager(PromptContext(
            system_prompt="STATIC SYSTEM PROMPT",
            user_context={"currentDate": "Today's date is 2026-07-06."},
            system_context={"git_status": "(clean)", "recent_commits": "abc123 init"},
        ))
        messages = [{"role": "user", "content": "hello"}]
        built = manager.prepend_user_context(messages)

        self.assertEqual(len(built), 3)
        self.assertEqual(built[0]["role"], "user")
        self.assertIn("Today's date", built[0]["content"])
        self.assertEqual(built[1]["role"], "user")
        self.assertIn("snapshot in time", built[1]["content"])
        self.assertIn("git_status", built[1]["content"])
        self.assertEqual(built[2], {"role": "user", "content": "hello"})
        self.assertEqual(messages, [{"role": "user", "content": "hello"}])

    def test_from_session_builds_cached_system_context_snapshot(self):
        with tempfile.TemporaryDirectory() as root:
            manager = PromptManager.from_session(self.make_session(root))

        self.assertNotIn("platform", manager.system_context)

    def test_prepend_user_context_includes_claude_md_and_date(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "CLAUDE.md").write_text("# Project rules\nUse tests.", encoding="utf-8")
            manager = PromptManager.from_session(self.make_session(root))
            messages = [{"role": "user", "content": "hello"}]
            built = manager.prepend_user_context(messages)

        self.assertEqual(len(built), 2)
        self.assertEqual(built[0]["role"], "user")
        self.assertIn("<system-reminder>", built[0]["content"])
        self.assertIn("Project rules", built[0]["content"])
        self.assertIn("Today's date", built[0]["content"])
        self.assertEqual(messages, [{"role": "user", "content": "hello"}])

    def test_without_project_context_still_includes_current_date(self):
        with tempfile.TemporaryDirectory() as root:
            manager = PromptManager.from_session(self.make_session(root))
            built = manager.prepend_user_context([])

        self.assertEqual(len(built), 1)
        self.assertIn("currentDate", manager.user_context)
        self.assertIn("Today's date", built[0]["content"])

    def test_memory_index_is_included_in_system_prompt(self):
        with tempfile.TemporaryDirectory() as root:
            memory_dir = Path(root, ".mini_claude_code", "memory")
            memory_dir.mkdir(parents=True)
            Path(memory_dir, "MEMORY.md").write_text("- Remember project facts", encoding="utf-8")
            manager = PromptManager.from_session(self.make_session(root))

        self.assertIn("# Memory", manager.system_prompt)
        self.assertIn("Remember project facts", manager.system_prompt)


class FakeLLM:
    def __init__(self, summary: str = "compact summary"):
        self.calls = []
        self.compact_calls = []
        self.summary = summary

    async def chat_completion(self, **kwargs):
        self.compact_calls.append(kwargs)
        return {
            "content": self.summary,
            "tool_calls": [],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    async def chat_completion_stream(self, **kwargs):
        self.calls.append(kwargs)
        yield {
            "type": "final",
            "content": "done",
            "thinking": "",
            "tool_calls": [],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "model": "test-model",
        }


class AgentPromptIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_uses_cached_prompt_manager_for_model_call(self):
        fake_llm = FakeLLM()
        manager = PromptManager(PromptContext(
            system_prompt="STATIC SYSTEM PROMPT",
            user_context={"currentDate": "Today's date is 2026-06-30."},
            system_context={"git_status": "(clean)"},
        ))
        agent = AgentLoop(fake_llm, prompt_manager=manager)

        events = [event async for event in agent.run("hello")]

        self.assertTrue(any(getattr(event, "reason", None) == "completed" for event in events))
        self.assertEqual(len(fake_llm.calls), 1)
        call = fake_llm.calls[0]
        self.assertEqual(call["system_prompt"], "STATIC SYSTEM PROMPT")
        self.assertEqual(call["messages"][0]["role"], "user")
        self.assertIn("<system-reminder>", call["messages"][0]["content"])
        self.assertEqual(call["messages"][1]["role"], "user")
        self.assertIn("snapshot in time", call["messages"][1]["content"])
        self.assertEqual(call["messages"][2], {"role": "user", "content": "hello"})

    async def test_agent_compacts_with_llm_before_model_call_when_over_threshold(self):
        fake_llm = FakeLLM(summary="Summary for continuing work")
        manager = PromptManager(PromptContext(
            system_prompt="STATIC SYSTEM PROMPT",
            user_context={},
            system_context={},
        ))
        agent = AgentLoop(fake_llm, prompt_manager=manager)
        agent.compactor.auto_compact_threshold = 100
        agent.compactor.auto_compact_buffer = 0
        agent.compactor.preserve_last_n = 2
        agent.read_file_state["/tmp/example.py"] = {
            "timestamp": 1,
            "content": "1\tprint('restored')\n",
        }
        initial_messages = [
            {"role": "user", "content": "old context " + ("x" * 500)},
            {"role": "assistant", "content": "old answer " + ("y" * 500)},
            {"role": "tool", "tool_call_id": "old_tool", "content": "z" * 500},
        ]

        events = [event async for event in agent.run("continue", initial_messages)]

        self.assertTrue(any(event.get("type") == "compact" for event in events if isinstance(event, dict)))
        self.assertEqual(len(fake_llm.compact_calls), 1)
        model_messages = fake_llm.calls[0]["messages"]
        self.assertIn("<compact-summary>", model_messages[0]["content"])
        self.assertNotIn("_is_compact_boundary", model_messages[0])
        self.assertIn("Summary for continuing work", model_messages[0]["content"])
        self.assertIn("Recent file context", model_messages[1]["content"])
        self.assertEqual(model_messages[-1], {"role": "user", "content": "continue"})

    async def test_agent_compaction_uses_prepended_context_for_token_check(self):
        fake_llm = FakeLLM(summary="Summary because context counted")
        manager = PromptManager(PromptContext(
            system_prompt="sys",
            user_context={"currentDate": "Today's date is 2026-07-05." + ("x" * 500)},
            system_context={},
        ))
        agent = AgentLoop(fake_llm, prompt_manager=manager)
        agent.compactor.auto_compact_threshold = 100
        agent.compactor.auto_compact_buffer = 0
        agent.compactor.preserve_last_n = 1
        initial_messages = [{"role": "user", "content": "small old"}]

        events = [event async for event in agent.run("small current", initial_messages)]

        self.assertTrue(any(event.get("type") == "compact" for event in events if isinstance(event, dict)))
        self.assertEqual(len(fake_llm.compact_calls), 1)

    async def test_agent_persists_compacted_context_for_process_restart(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(root)
            fake_llm = FakeLLM(summary="Restart-safe summary")
            manager = PromptManager(PromptContext(
                system_prompt="STATIC SYSTEM PROMPT",
                user_context={},
                system_context={},
            ))
            agent = AgentLoop(
                fake_llm,
                history_store=history,
                prompt_manager=manager,
                session=SessionState(
                    session_id="compact-restart",
                    cwd=root,
                    project_root=root,
                    model="test-model",
                    auto_compact_enabled=True,
                ),
            )
            agent.compactor.auto_compact_threshold = 100
            agent.compactor.auto_compact_buffer = 0
            agent.compactor.preserve_last_n = 1
            initial_messages = [
                {"role": "user", "content": "discard me " + ("x" * 600)},
                {"role": "assistant", "content": "recent answer"},
            ]

            _ = [event async for event in agent.run("continue", initial_messages)]
            history.dispose()

            resumed = HistoryStore(root).get_messages_for_model("compact-restart")
            serialized = str(resumed)
            self.assertIn("Restart-safe summary", serialized)
            self.assertIn("done", serialized)
            self.assertNotIn("discard me", serialized)

    async def test_agent_does_not_full_compact_when_under_threshold(self):
        fake_llm = FakeLLM()
        manager = PromptManager(PromptContext(
            system_prompt="STATIC SYSTEM PROMPT",
            user_context={},
            system_context={},
        ))
        agent = AgentLoop(fake_llm, prompt_manager=manager)
        agent.compactor.auto_compact_threshold = 100000
        agent.compactor.auto_compact_buffer = 0

        events = [event async for event in agent.run("small")]

        self.assertTrue(any(getattr(event, "reason", None) == "completed" for event in events))
        self.assertEqual(fake_llm.compact_calls, [])
        self.assertEqual(fake_llm.calls[0]["messages"], [{"role": "user", "content": "small"}])

    async def test_agent_records_request_prompt_snapshot_without_breaking_resume(self):
        with tempfile.TemporaryDirectory() as root:
            history = HistoryStore(project_root=root)
            fake_llm = FakeLLM()
            manager = PromptManager(PromptContext(
                system_prompt="STATIC SYSTEM PROMPT",
                user_context={"currentDate": "Today's date is 2026-07-05."},
                system_context={"git_status": "(clean)"},
            ))
            agent = AgentLoop(fake_llm, history_store=history, prompt_manager=manager)
            agent.session.session_id = "history-test"

            events = [event async for event in agent.run("hello")]
            history.flush("history-test")

            self.assertTrue(any(getattr(event, "reason", None) == "completed" for event in events))
            entries = history.load_session("history-test")
            self.assertTrue(any(e.type == "system_prompt" for e in entries))
            context_entries = [
                e for e in entries
                if e.type == "user" and e.message.get("is_request_context")
            ]
            self.assertEqual(len(context_entries), 2)
            self.assertIn("<system-reminder>", context_entries[0].message["content"])
            self.assertIn("snapshot in time", context_entries[1].message["content"])

            resumed = history.get_messages_for_model("history-test")
            self.assertEqual(resumed[0], {"role": "user", "content": "hello"})
            self.assertFalse(any(
                msg.get("role") == "system" or msg.get("content", "").startswith("<system-reminder>")
                for msg in resumed
            ))


if __name__ == "__main__":
    unittest.main()
