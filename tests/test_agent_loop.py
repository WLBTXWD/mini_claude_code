import unittest

from core.agent import AgentLoop, AgentResult
from core.prompt_manager import PromptContext, PromptManager
import state.session as session_state


def final_event(content="", tool_calls=None):
    return {
        "type": "final",
        "content": content,
        "thinking": "",
        "tool_calls": tool_calls or [],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
        "model": "deepseek-v4-flash",
    }


class ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def chat_completion_stream(self, **kwargs):
        self.calls.append(kwargs)
        events = self.responses.pop(0)
        for event in events:
            yield event


class AgentLoopCharacterizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        session_state.reset_session()
        session = session_state.get_session()
        session.session_id = "agent-test"
        session.model = "deepseek-v4-flash"
        session.max_turns = 5
        session.auto_compact_enabled = False
        session.cwd = "."
        self.prompt_manager = PromptManager(PromptContext(
            system_prompt="test system prompt",
            user_context={},
            system_context={},
        ))

    def tearDown(self):
        session_state.reset_session()

    async def test_plain_text_response_completes_and_tracks_usage(self):
        llm = ScriptedLLM([[
            {"type": "text_delta", "text": "hello"},
            final_event("hello"),
        ]])
        agent = AgentLoop(llm, prompt_manager=self.prompt_manager)

        events = [event async for event in agent.run("hi")]

        self.assertTrue(any(
            isinstance(event, dict) and event.get("type") == "text"
            for event in events
        ))
        result = next(event for event in events if isinstance(event, AgentResult))
        self.assertEqual(result.reason, "completed")
        self.assertEqual(result.total_output, "hello")
        self.assertEqual(result.turn_count, 1)
        self.assertEqual(session_state.get_session().total_input_tokens, 3)
        self.assertEqual(session_state.get_session().total_output_tokens, 2)

    async def test_tool_result_is_added_before_next_model_call(self):
        tool_call = {"id": "call-1", "name": "MissingTool", "input": {}}
        llm = ScriptedLLM([
            [final_event(tool_calls=[tool_call])],
            [final_event("after tool")],
        ])
        agent = AgentLoop(llm, prompt_manager=self.prompt_manager)

        events = [event async for event in agent.run("use a tool")]

        self.assertEqual(len(llm.calls), 2)
        second_messages = llm.calls[1]["messages"]
        self.assertEqual(second_messages[-1]["role"], "tool")
        self.assertEqual(second_messages[-1]["tool_call_id"], "call-1")
        self.assertIn("Tool not found", second_messages[-1]["content"])
        result = next(event for event in events if isinstance(event, AgentResult))
        self.assertEqual(result.reason, "completed")
        self.assertEqual(result.turn_count, 2)

    async def test_tool_loop_stops_at_max_turns(self):
        tool_call = {"id": "call-1", "name": "MissingTool", "input": {}}
        llm = ScriptedLLM([[final_event(tool_calls=[tool_call])]])
        agent = AgentLoop(llm, prompt_manager=self.prompt_manager)

        events = [
            event async for event in agent.run("loop", max_turns_override=1)
        ]

        result = next(event for event in events if isinstance(event, AgentResult))
        self.assertEqual(result.reason, "max_turns")
        self.assertEqual(result.turn_count, 1)
        self.assertEqual(len(llm.calls), 1)

    async def test_empty_model_stream_returns_model_error(self):
        llm = ScriptedLLM([[]])
        agent = AgentLoop(llm, prompt_manager=self.prompt_manager)

        events = [event async for event in agent.run("hello")]

        result = next(event for event in events if isinstance(event, AgentResult))
        self.assertEqual(result.reason, "model_error")
        self.assertEqual(result.error, "No response from model")


if __name__ == "__main__":
    unittest.main()
