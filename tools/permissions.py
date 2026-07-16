"""Minimal non-interactive tool permission policy."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pydantic import BaseModel

    from .base import Tool, ToolUseContext


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    reason: str = ""


class PermissionPolicy:
    """Apply explicit allow/deny rules and an optional read-only mode."""

    def __init__(
        self,
        *,
        allow_tools: set[str] | None = None,
        deny_tools: set[str] | None = None,
        read_only: bool = False,
    ) -> None:
        self.allow_tools = frozenset(allow_tools) if allow_tools is not None else None
        self.deny_tools = frozenset(deny_tools or ())
        self.read_only = read_only

    async def check(
        self,
        tool: "Tool",
        parsed_input: "BaseModel",
        context: "ToolUseContext",
    ) -> PermissionDecision:
        del context
        if tool.name in self.deny_tools:
            return PermissionDecision(False, f"Permission denied for tool: {tool.name}")
        if self.allow_tools is not None and tool.name not in self.allow_tools:
            return PermissionDecision(False, f"Tool is not in the allow list: {tool.name}")
        if self.read_only and not tool.is_read_only(parsed_input):
            return PermissionDecision(False, f"Read-only mode denied tool: {tool.name}")
        return PermissionDecision(True)
