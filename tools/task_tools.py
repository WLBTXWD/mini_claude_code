"""
Task management tools (对应 src/tools/TaskCreateTool, TaskUpdateTool, etc.)

简化的任务管理：创建、列出、更新、获取、停用结构化任务。
用于 LLM 追踪复杂多步骤任务的进度。
"""
import json
from typing import Any

from pydantic import BaseModel, Field

from .base import Tool, ToolResult, ToolUseContext


def _agent_tasks():
    from agents.runner import get_all_tasks
    return get_all_tasks()


def _running_agent_tasks():
    from agents.runner import get_running_tasks
    return get_running_tasks()


def _agent_task_by_id(agent_id):
    from agents.runner import get_task
    return get_task(agent_id)


# Internal structured task store (separate from AgentTask)
_structured_tasks: dict[str, dict[str, Any]] = {}


# === TaskCreate ===

class TaskCreateInput(BaseModel):
    subject: str = Field(description="A brief, actionable title in imperative form")
    description: str = Field(description="Detailed description of what needs to be done")
    activeForm: str = Field(
        default="",
        description="Present continuous form shown in spinner when in_progress",
    )
    metadata: dict[str, Any] = Field(
        default_factory=dict,
        description="Arbitrary metadata to attach to the task",
    )


class TaskCreateTool(Tool):
    """Create a structured task for progress tracking"""

    def __init__(self):
        super().__init__(
            name="TaskCreate",
            description=(
                "Create a structured task item for tracking progress. "
                "Use this to break down complex work into trackable items."
            ),
            input_schema=TaskCreateInput,
        )

    async def call(self, input_data: TaskCreateInput, context: ToolUseContext) -> ToolResult:
        task_id = str(len(_structured_tasks) + 1)
        _structured_tasks[task_id] = {
            "id": task_id,
            "subject": input_data.subject,
            "description": input_data.description,
            "status": "pending",
        }
        return ToolResult(
            output=f"Task #{task_id} created: {input_data.subject}",
            metadata={"task_id": task_id},
        )


# === TaskList ===

class TaskListInput(BaseModel):
    """No parameters needed — lists all tasks"""
    pass


class TaskListTool(Tool):
    """List all current tasks"""

    def __init__(self):
        super().__init__(
            name="TaskList",
            description="List all current structured tasks and agent tasks.",
            input_schema=TaskListInput,
        )

    def is_concurrent_safe(self, parsed_input: TaskListInput) -> bool:
        return True

    def is_read_only(self, parsed_input: TaskListInput) -> bool:
        return True

    async def call(self, input_data: TaskListInput, context: ToolUseContext) -> ToolResult:
        lines = ["## Structured Tasks"]
        if not _structured_tasks:
            lines.append("(none)")
        else:
            for t in _structured_tasks.values():
                status = t["status"]
                lines.append(f"  #{t['id']} [{status}] {t['subject']}")

        lines.append("")
        lines.append("## Agent Tasks")
        agent_tasks = _agent_tasks()
        if not agent_tasks:
            lines.append("(none)")
        else:
            for t in agent_tasks:
                lines.append(f"  [{t.status}] {t.agent_type}: {t.description} (id={t.agent_id})")

        return ToolResult(output="\n".join(lines))


# === TaskUpdate ===

class TaskUpdateInput(BaseModel):
    taskId: str = Field(description="The ID of the task to update")
    status: str = Field(
        description="New status: pending, in_progress, completed. Use 'deleted' to remove.",
    )
    subject: str = Field(default="", description="New subject for the task")
    description: str = Field(default="", description="New description for the task")


class TaskUpdateTool(Tool):
    """Update task status or details"""

    def __init__(self):
        super().__init__(
            name="TaskUpdate",
            description="Update a task's status or details. Mark tasks as in_progress when starting, completed when done.",
            input_schema=TaskUpdateInput,
        )

    async def call(self, input_data: TaskUpdateInput, context: ToolUseContext) -> ToolResult:
        task = _structured_tasks.get(input_data.taskId)
        if task is None:
            return ToolResult(
                output=f"Task #{input_data.taskId} not found",
                is_error=True,
            )

        if input_data.status == "deleted":
            del _structured_tasks[input_data.taskId]
            return ToolResult(output=f"Task #{input_data.taskId} deleted")

        task["status"] = input_data.status
        if input_data.subject:
            task["subject"] = input_data.subject
        if input_data.description:
            task["description"] = input_data.description
        return ToolResult(output=f"Task #{input_data.taskId} updated to {input_data.status}")


# === TaskGet ===

class TaskGetInput(BaseModel):
    taskId: str = Field(description="The ID of the task to retrieve")


class TaskGetTool(Tool):
    """Get details of a single task"""

    def __init__(self):
        super().__init__(
            name="TaskGet",
            description="Retrieve the full details of a task by its ID.",
            input_schema=TaskGetInput,
        )

    def is_concurrent_safe(self, parsed_input: TaskGetInput) -> bool:
        return True

    def is_read_only(self, parsed_input: TaskGetInput) -> bool:
        return True

    async def call(self, input_data: TaskGetInput, context: ToolUseContext) -> ToolResult:
        # Check structured tasks first
        task = _structured_tasks.get(input_data.taskId)
        if task:
            return ToolResult(
                output=json.dumps(task, ensure_ascii=False, indent=2),
                metadata={"task_id": input_data.taskId},
            )

        # Check agent tasks
        agent_task = _agent_task_by_id(input_data.taskId)
        if agent_task:
            data = {
                "agent_id": agent_task.agent_id,
                "agent_type": agent_task.agent_type,
                "status": agent_task.status,
                "description": agent_task.description,
                "result": str(agent_task.result) if agent_task.result else None,
                "error": agent_task.error,
            }
            return ToolResult(
                output=json.dumps(data, ensure_ascii=False, indent=2),
                metadata={"task_id": input_data.taskId},
            )

        return ToolResult(
            output=f"Task #{input_data.taskId} not found",
            is_error=True,
        )


# === TaskOutput ===

class TaskOutputInput(BaseModel):
    taskId: str = Field(description="The ID of the task to get output from")
    block: bool = Field(
        default=True,
        description="Whether to wait for task completion (true) or return current status (false)",
    )
    timeout: int = Field(
        default=30000,
        description="Max wait time in milliseconds",
    )


class TaskOutputTool(Tool):
    """Read output from a running or completed agent task"""

    def __init__(self):
        super().__init__(
            name="TaskOutput",
            description=(
                "Retrieve output from a running or completed agent task. "
                "Use block=true (default) to wait for completion, or block=false for current status."
            ),
            input_schema=TaskOutputInput,
        )

    def is_concurrent_safe(self, parsed_input: TaskOutputInput) -> bool:
        return True

    def is_read_only(self, parsed_input: TaskOutputInput) -> bool:
        return True

    async def call(self, input_data: TaskOutputInput, context: ToolUseContext) -> ToolResult:
        import asyncio

        agent_task = _agent_task_by_id(input_data.taskId)
        if agent_task is None:
            return ToolResult(
                output=f"Agent task {input_data.taskId} not found",
                is_error=True,
            )

        if agent_task.status == "running" and input_data.block:
            # Wait for completion
            waited = 0
            while agent_task.status == "running" and waited < input_data.timeout:
                await asyncio.sleep(0.5)
                waited += 500

        if agent_task.status == "completed":
            return ToolResult(
                output=str(agent_task.result) if agent_task.result else "(no output)",
                metadata={"task_id": input_data.taskId, "status": "completed"},
            )
        elif agent_task.status == "failed":
            return ToolResult(
                output=f"Task failed: {agent_task.error}",
                is_error=True,
                metadata={"task_id": input_data.taskId, "status": "failed"},
            )
        elif agent_task.status == "running":
            return ToolResult(
                output="Task is still running...",
                metadata={"task_id": input_data.taskId, "status": "running"},
            )
        else:
            return ToolResult(
                output=f"Task status: {agent_task.status}",
                metadata={"task_id": input_data.taskId, "status": agent_task.status},
            )


# === TaskStop ===

class TaskStopInput(BaseModel):
    taskId: str = Field(description="The ID of the task to stop")


class TaskStopTool(Tool):
    """Stop a running agent task"""

    def __init__(self):
        super().__init__(
            name="TaskStop",
            description="Stop a running background agent task by its ID.",
            input_schema=TaskStopInput,
        )

    async def call(self, input_data: TaskStopInput, context: ToolUseContext) -> ToolResult:
        agent_task = _agent_task_by_id(input_data.taskId)
        if agent_task is None:
            return ToolResult(
                output=f"Agent task {input_data.taskId} not found",
                is_error=True,
            )
        agent_task.status = "killed"
        return ToolResult(output=f"Task {input_data.taskId} stopped.")
