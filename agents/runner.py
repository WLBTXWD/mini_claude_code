"""
Sub-Agent Runner (对应 src/tools/AgentTool/runAgent.ts + src/utils/forkedAgent.ts)

核心设计：
1. 上下文隔离 — clone parent's read_file_state
2. 工具过滤 — 按 AgentDefinition 过滤工具
3. 复用 AgentLoop — 注入 agent system_prompt + filtered tools + max_turns
"""
import asyncio
import json
import uuid
from typing import Any, AsyncGenerator, Callable
from contextlib import nullcontext

from core.agent import AgentLoop, AgentResult
from core.prompt_manager import PromptManager
from history.store import HistoryStore
from tools.base import ToolUseContext
from tools.permissions import PermissionPolicy
from tools.registry import ToolRegistry, create_default_registry
from .types import AgentDefinition, AgentTask


# Track agent tasks (persistent across turns)
_agent_tasks: dict[str, AgentTask] = {}

# Pending task notifications (background agents that finished)
_pending_notifications: list[dict[str, Any]] = []

# 子 agent 禁用的工具 (对应 ALL_AGENT_DISALLOWED_TOOLS)
_SUBAGENT_DISALLOWED_TOOLS = {
    "Task",         # 防止无限嵌套
    "TaskStop",     # 子 agent 不能停其他任务
    "TaskOutput",   # 子 agent 不能读其他任务输出
}


def register_task(task: AgentTask) -> None:
    _agent_tasks[task.agent_id] = task


def get_task(agent_id: str) -> AgentTask | None:
    return _agent_tasks.get(agent_id)


def get_all_tasks() -> list[AgentTask]:
    return list(_agent_tasks.values())


def get_running_tasks() -> list[AgentTask]:
    return [t for t in _agent_tasks.values() if t.status == "running"]


def resolve_agent_tools(
    agent_def: AgentDefinition,
    registry: ToolRegistry | None = None,
) -> list[str]:
    """Resolve the effective tool list for an agent definition (对应 filterToolsForAgent)."""
    active_registry = registry or create_default_registry()
    all_tool_names = [tool.name for tool in active_registry.tools]

    if agent_def.tools == ["*"]:
        # All tools except disallowed
        disallowed = set(_SUBAGENT_DISALLOWED_TOOLS) | set(agent_def.disallowed_tools)
        return [n for n in all_tool_names if n not in disallowed]
    else:
        # Whitelist minus disallowed
        allowed = set(agent_def.tools) - set(agent_def.disallowed_tools) - set(_SUBAGENT_DISALLOWED_TOOLS)
        return [n for n in all_tool_names if n in allowed]


class SubAgentRunner:
    """Sub-agent 执行器 (对应 runAgent() in runAgent.ts)"""

    def __init__(
        self,
        llm_client: Any,
        session: Any,
        tool_registry: ToolRegistry | None = None,
        permission_policy: PermissionPolicy | None = None,
        tracer: Any = None,
    ):
        self.llm = llm_client
        self.session = session
        self.tool_registry = tool_registry or create_default_registry()
        self.permission_policy = permission_policy or PermissionPolicy()
        self.tracer = tracer

    async def run(
        self,
        agent_def: AgentDefinition,
        user_prompt: str,
        parent_context: ToolUseContext,
    ) -> tuple[str, dict[str, int], int]:
        """
        同步运行子 agent，返回 (content, usage, tool_call_count)

        复用 AgentLoop.run()，注入 agent 特定参数。
        """
        tool_filter = resolve_agent_tools(agent_def, self.tool_registry)
        system_prompt = agent_def.system_prompt

        # Generate subagent ID and create dedicated history store
        agent_id = uuid.uuid4().hex[:8]
        subagent_history = HistoryStore(
            project_root=parent_context.cwd,
            subagent_id=agent_id,
        )

        # Record fork context
        subagent_history.write_system_prompt(
            f"[SubAgent: {agent_def.agent_type}] Forked from parent session",
            session_id="",
        )

        # AgentLoop with subagent history (对应 createSubagentContext: 隔离的 context)
        agent = AgentLoop(
            llm_client=self.llm,
            history_store=subagent_history,
            prompt_manager=None,   # system_prompt_override 替代
            session=self.session,
            tool_registry=self.tool_registry,
            permission_policy=self.permission_policy,
            tracer=self.tracer,
        )

        # 隔离 read_file_state (对应 cloneFileStateCache)
        agent.read_file_state = dict(parent_context.read_file_state)

        content = ""
        usage: dict[str, int] = {}
        tool_call_count = 0

        span_context = (
            self.tracer.span("subagent", {
                "agent_id": agent_id,
                "agent_type": agent_def.agent_type,
                "prompt_length": len(user_prompt),
            })
            if self.tracer is not None
            else nullcontext(None)
        )
        with span_context as subagent_span:
            async for event in agent.run(
                user_message=user_prompt,
                system_prompt_override=system_prompt,
                tool_filter=tool_filter,
                max_turns_override=agent_def.max_turns,
            ):
                if isinstance(event, AgentResult):
                    content = event.total_output or ""
                    tool_call_count = event.turn_count
                    if subagent_span is not None:
                        subagent_span.add_attributes(
                            reason=event.reason,
                            turn_count=event.turn_count,
                        )
                elif isinstance(event, dict) and event.get("type") == "text":
                    content += event.get("content", "")

        if self.tracer is not None:
            with self.tracer.span("history.flush", {"scope": "subagent"}):
                subagent_history.flush_all()
        else:
            subagent_history.flush_all()
        return content, usage, tool_call_count

    async def run_background(
        self,
        agent_def: AgentDefinition,
        user_prompt: str,
        parent_context: ToolUseContext,
        description: str,
    ) -> AgentTask:
        """
        后台异步运行子 agent (对应 registerAsyncAgent + runAsyncAgentLifecycle)

        返回 AgentTask，执行完成后 task.result 会被设置。
        """
        agent_id = str(uuid.uuid4())[:8]
        task = AgentTask(
            agent_id=agent_id,
            agent_type=agent_def.agent_type,
            status="running",
            description=description,
            prompt=user_prompt,
        )
        register_task(task)

        async def _run():
            try:
                content, usage, tool_count = await self.run(
                    agent_def, user_prompt, parent_context,
                )
                task.status = "completed"
                task.result = content
                task.usage = usage
            except Exception as e:
                task.status = "failed"
                task.error = str(e)
            # Enqueue notification for main agent loop to inject
            notification = self.build_task_notification(task)
            _pending_notifications.append(notification)

        asyncio.create_task(_run())
        return task

    def build_task_notification(self, task: AgentTask) -> dict[str, Any]:
        """生成 task-notification 消息 (对应 enqueueAgentNotification XML)"""
        status_xml = {
            "completed": "completed",
            "failed": "failed",
            "killed": "killed",
        }.get(task.status, "unknown")

        result_text = ""
        if task.result:
            result_text = str(task.result)
        elif task.error:
            result_text = f"Error: {task.error}"

        content = (
            "<task-notification>\n"
            f"  <task-id>{task.agent_id}</task-id>\n"
            f"  <status>{status_xml}</status>\n"
            f"  <summary>{task.description}</summary>\n"
            f"  <result>{result_text}</result>\n"
            f"  <usage>\n"
            f"    <total_tokens>{task.usage.get('total_tokens', 0)}</total_tokens>\n"
            f"    <duration_ms>N/A</duration_ms>\n"
            f"  </usage>\n"
            "</task-notification>"
        )
        return {
            "role": "user",
            "content": content,
            "metadata": {"is_task_notification": True, "agent_id": task.agent_id},
        }


def drain_task_notifications() -> list[dict[str, Any]]:
    """Drain and return all pending background task notifications.

    Called by AgentLoop at the start of each turn to inject completed
    background agent results into the conversation. Corresponds to
    drainPendingMessages() in the Claude Code task lifecycle.
    """
    global _pending_notifications
    notifications = _pending_notifications[:]
    _pending_notifications.clear()
    return notifications
