"""工具注册表 — 管理所有可用工具"""
from .base import Tool
from .bash_tool import BashTool
from .file_tools import FileReadTool, FileWriteTool, FileEditTool
from .search_tools import GlobTool, GrepTool
from .web_tool import WebFetchTool
from .todo_tool import TodoWriteTool
from .task_tool import TaskTool
from .task_tools import (
    TaskCreateTool,
    TaskListTool,
    TaskUpdateTool,
    TaskGetTool,
    TaskOutputTool,
    TaskStopTool,
)

_all_tools: list[Tool] = [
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
]


def get_all_tools(tool_filter: list[str] | None = None) -> list[Tool]:
    """返回所有可用工具，可选按名称过滤 (对应 assembleToolPool)"""
    if tool_filter is None:
        return _all_tools
    return [t for t in _all_tools if t.name in tool_filter]


def find_tool_by_name(name: str) -> Tool | None:
    for tool in _all_tools:
        if tool.name == name:
            return tool
    return None
