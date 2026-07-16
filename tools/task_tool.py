"""
Task Tool — Sub-agent spawning (对应 src/tools/AgentTool/AgentTool.tsx)

这是整个 sub-agent 系统的入口工具。LLM 通过调用此工具来派生子 agent。
"""
import json
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from agents.definitions import BUILTIN_AGENTS
from .base import Tool, ToolResult, ToolUseContext


class SubAgentType(str, Enum):
    GENERAL_PURPOSE = "general-purpose"
    EXPLORE = "Explore"
    PLAN = "Plan"


class TaskInput(BaseModel):
    description: str = Field(description="A short (3-5 word) description of the task")
    prompt: str = Field(description="The task for the agent to perform")
    subagent_type: str = Field(
        default="general-purpose",
        description="The type of specialized agent to use for this task. "
                    "Available types: general-purpose, Explore, Plan. "
                    "See agent descriptions for details.",
    )
    model: str = Field(
        default="",
        description="Optional model to use for this agent. If not specified, inherits from parent.",
    )
    run_in_background: bool = Field(
        default=False,
        description="Set to true to run this agent in the background. "
                    "You will be automatically notified when it completes.",
    )


TASK_TOOL_DESCRIPTION = """Launch a new agent to handle complex, multi-step tasks autonomously.

The Task tool launches specialized agents (subprocesses) that autonomously handle complex tasks. Each agent type has specific capabilities and tools available to it.

Available agent types and the tools they have access to:
- general-purpose: General-purpose agent for researching complex questions, searching for code, and executing multi-step tasks. When you are searching for a keyword or file and are not confident that you will find the right match in the first few tries, use this agent to perform the search for you. (Tools: All tools except Task, TaskStop, TaskOutput)
- Explore: Fast agent specialized for exploring codebases. Use this when you need to quickly find files by patterns (eg. "src/components/**/*.tsx"), search code for keywords (eg. "API endpoints"), or answer questions about the codebase (eg. "how do API endpoints work?"). (Tools: Bash, Read, Glob, Grep, WebFetch, WebSearch)
- Plan: Software architect agent for designing implementation plans. Use this when you need to plan the implementation strategy for a task. Returns step-by-step plans, identifies critical files, and considers architectural trade-offs. (Tools: Read, Glob, Grep, WebFetch, WebSearch)

Usage notes:
- Always include a short description (3-5 words) summarizing what the agent will do
- Launch multiple agents concurrently whenever possible; use a single message with multiple tool uses
- When the agent is done, it returns a single message. The result is NOT visible to the user — you should send a text message with a concise summary of the result.
- You can optionally run agents in the background using the run_in_background parameter. When an agent runs in the background, you will be automatically notified when it completes.
- The agent's outputs should generally be trusted
- Clearly tell the agent whether you expect it to write code or just to do research (search, file reads, web fetches, etc.), since it is not aware of the user's intent
- If the agent description mentions that it should be used proactively, then you should try your best to use it without the user having to ask for it first."""


class TaskTool(Tool):
    """Task tool — spawn sub-agents"""

    def __init__(self):
        super().__init__(
            name="Task",
            description=TASK_TOOL_DESCRIPTION,
            input_schema=TaskInput,
        )

    def is_concurrent_safe(self, parsed_input: TaskInput) -> bool:
        return False  # Task tool execution is exclusive

    async def call(
        self,
        input_data: TaskInput,
        context: ToolUseContext,
    ) -> ToolResult:
        # Resolve agent definition
        agent_def = BUILTIN_AGENTS.get(input_data.subagent_type)
        if agent_def is None:
            available = ", ".join(BUILTIN_AGENTS.keys())
            return ToolResult(
                output=f"Unknown agent type: '{input_data.subagent_type}'. Available: {available}",
                is_error=True,
            )

        session = context.session
        if session is None:
            # Compatibility for direct tool calls outside AppRuntime.
            from state.session import get_session
            session = get_session()
        from agents.runner import SubAgentRunner
        runner = SubAgentRunner(
            llm_client=context.llm_client,
            session=session,
            tool_registry=context.tool_registry,
            permission_policy=context.permission_policy,
            tracer=context.tracer,
        )

        if input_data.run_in_background:
            task = await runner.run_background(
                agent_def=agent_def,
                user_prompt=input_data.prompt,
                parent_context=context,
                description=input_data.description,
            )
            return ToolResult(
                output=json.dumps({
                    "status": "async_launched",
                    "agentId": task.agent_id,
                    "description": input_data.description,
                    "prompt": input_data.prompt,
                }, ensure_ascii=False),
                metadata={"task_id": task.agent_id, "status": "async_launched"},
            )
        else:
            # Run synchronously
            content, usage, tool_count = await runner.run(
                agent_def=agent_def,
                user_prompt=input_data.prompt,
                parent_context=context,
            )
            return ToolResult(
                output=json.dumps({
                    "status": "completed",
                    "agentId": "sync",
                    "content": content,
                    "totalToolUseCount": tool_count,
                    "usage": usage,
                }, ensure_ascii=False),
                metadata={"tool_count": tool_count},
            )
