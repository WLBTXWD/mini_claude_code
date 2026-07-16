import tempfile
import unittest
import json

from cli.config import AppConfig
from core.agent import AgentResult
from core.runtime import AppRuntime, RuntimeCommandError
from llm.client import LLMClient


def final_event(content: str):
    return {
        "type": "final",
        "content": content,
        "thinking": "",
        "tool_calls": [],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
        "model": "deepseek-v4-pro",
    }


class ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.model = "deepseek-v4-pro"
        self.close_count = 0

    async def chat_completion_stream(self, **kwargs):
        self.calls.append(kwargs)
        for event in self.responses.pop(0):
            yield event

    async def aclose(self):
        self.close_count += 1


def make_config(root: str) -> AppConfig:
    return AppConfig(
        provider="deepseek",
        api_key="test-key",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
        max_turns=5,
        verify_ssl=True,
        auto_compact_enabled=False,
        cwd=root,
        project_root=root,
    )


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_llm_client_close_is_idempotent(self):
        client = LLMClient(api_key="test-key")

        await client.aclose()
        await client.aclose()

        self.assertTrue(client._http_client.is_closed)

    async def test_same_conversation_reuses_agent_and_prior_messages(self):
        with tempfile.TemporaryDirectory() as root:
            llm = ScriptedLLM([
                [final_event("first answer")],
                [final_event("second answer")],
            ])
            runtime = AppRuntime.create(make_config(root), llm_client=llm)
            original_agent = runtime.agent

            first = [event async for event in runtime.run_turn("first question")]
            second = [event async for event in runtime.run_turn("second question")]

            self.assertIs(runtime.agent, original_agent)
            self.assertTrue(any(isinstance(event, AgentResult) for event in first))
            self.assertTrue(any(isinstance(event, AgentResult) for event in second))
            self.assertEqual(llm.calls[1]["messages"][-3:], [
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "first answer"},
                {"role": "user", "content": "second question"},
            ])
            self.assertEqual(len(runtime.messages), 4)
            await runtime.aclose()

    async def test_clear_and_resume_replace_conversation_atomically(self):
        with tempfile.TemporaryDirectory() as root:
            llm = ScriptedLLM([[final_event("saved answer")]])
            runtime = AppRuntime.create(make_config(root), llm_client=llm)
            old_session_id = runtime.session.session_id
            old_agent = runtime.agent
            _ = [event async for event in runtime.run_turn("save this")]

            cleared_id = runtime.clear_session()

            self.assertEqual(cleared_id, old_session_id)
            self.assertNotEqual(runtime.session.session_id, old_session_id)
            self.assertIsNot(runtime.agent, old_agent)
            self.assertEqual(runtime.messages, [])

            count = runtime.resume_session(old_session_id)

            self.assertEqual(count, 2)
            self.assertEqual(runtime.session.session_id, old_session_id)
            self.assertEqual(runtime.session.resume_session_id, old_session_id)
            self.assertEqual(runtime.messages[-1]["content"], "saved answer")
            await runtime.aclose()

    async def test_model_switch_is_validated_and_rebuilds_model_dependencies(self):
        with tempfile.TemporaryDirectory() as root:
            llm = ScriptedLLM([])
            runtime = AppRuntime.create(make_config(root), llm_client=llm)
            old_agent = runtime.agent

            runtime.set_model("deepseek-v4-flash")

            self.assertEqual(runtime.session.model, "deepseek-v4-flash")
            self.assertEqual(llm.model, "deepseek-v4-flash")
            self.assertIsNot(runtime.agent, old_agent)
            with self.assertRaisesRegex(RuntimeCommandError, "unsupported model"):
                runtime.set_model("deepseek-chat")
            await runtime.aclose()

    async def test_close_is_idempotent(self):
        with tempfile.TemporaryDirectory() as root:
            llm = ScriptedLLM([])
            runtime = AppRuntime.create(make_config(root), llm_client=llm)

            await runtime.aclose()
            await runtime.aclose()

            self.assertEqual(llm.close_count, 1)

    async def test_model_failure_is_diagnosable_from_local_trace(self):
        with tempfile.TemporaryDirectory() as root:
            llm = ScriptedLLM([[]])
            runtime = AppRuntime.create(make_config(root), llm_client=llm)

            events = [event async for event in runtime.run_turn("private prompt")]
            summary = runtime.diagnostic_summary()
            trace_path = runtime.tracer.path
            await runtime.aclose()

            result = next(event for event in events if isinstance(event, AgentResult))
            self.assertEqual(result.reason, "model_error")
            trace_events = [
                json.loads(line)
                for line in trace_path.read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(any(
                event["event"] == "model.request" and event.get("status") == "error"
                for event in trace_events
            ))
            self.assertTrue(any(
                event["event"] == "query" and event.get("status") == "error"
                for event in trace_events
            ))
            self.assertNotIn("private prompt", trace_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(summary["error_count"], 1)


if __name__ == "__main__":
    unittest.main()
