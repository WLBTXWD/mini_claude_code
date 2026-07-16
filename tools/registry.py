"""Explicit tool registry and default tool-pool factory."""
from __future__ import annotations

from collections.abc import Iterable

from .base import Tool
from .bash_tool import BashTool
from .file_tools import FileEditTool, FileReadTool, FileWriteTool
from .search_tools import GlobTool, GrepTool
from .task_tool import TaskTool
from .task_tools import (
    TaskCreateTool,
    TaskGetTool,
    TaskListTool,
    TaskOutputTool,
    TaskStopTool,
    TaskUpdateTool,
)
from .todo_tool import TodoWriteTool
from .web_tool import WebFetchTool


class ToolRegistry:
    """Immutable, duplicate-free collection used for schema and execution."""

    def __init__(self, tools: Iterable[Tool]):
        items = tuple(tools)
        by_name: dict[str, Tool] = {}
        for tool in items:
            if tool.name in by_name:
                raise ValueError(f"duplicate tool name: {tool.name}")
            by_name[tool.name] = tool
        self._tools = items
        self._by_name = by_name

    @property
    def tools(self) -> tuple[Tool, ...]:
        return self._tools

    def find(self, name: str) -> Tool | None:
        return self._by_name.get(name)

    def select(self, names: Iterable[str] | None = None) -> "ToolRegistry":
        if names is None:
            return self
        allowed = set(names)
        return ToolRegistry(tool for tool in self._tools if tool.name in allowed)

    def schemas(self) -> list[dict]:
        return [tool.to_openai_schema() for tool in self._tools]


def create_default_registry() -> ToolRegistry:
    """Build fresh runtime-owned tool instances."""
    return ToolRegistry([
        BashTool(),
        FileReadTool(),
        FileWriteTool(),
        FileEditTool(),
        GlobTool(),
        GrepTool(),
        WebFetchTool(),
        TodoWriteTool(),
        TaskTool(),
        TaskCreateTool(),
        TaskListTool(),
        TaskUpdateTool(),
        TaskGetTool(),
        TaskOutputTool(),
        TaskStopTool(),
    ])
