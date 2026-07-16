"""Tool scheduling with explicit registry and permission dependencies."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, AsyncGenerator

from .base import ToolUseContext
from .permissions import PermissionPolicy
from .registry import ToolRegistry, create_default_registry


@dataclass
class MessageUpdate:
    message: dict[str, Any] | None = None


class ToolOrchestrator:
    """Run consecutive safe tools concurrently and unsafe tools exclusively."""

    def __init__(
        self,
        registry: ToolRegistry | None = None,
        permission_policy: PermissionPolicy | None = None,
        max_concurrency: int = 10,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        self.registry = registry or create_default_registry()
        self.permission_policy = permission_policy or PermissionPolicy()
        self.max_concurrency = max_concurrency

    def partition_tool_calls(
        self,
        tool_use_blocks: list[dict[str, Any]],
    ) -> list[list[dict[str, Any]]]:
        batches: list[list[dict[str, Any]]] = []
        current_safe_batch: list[dict[str, Any]] = []

        for block in tool_use_blocks:
            tool = self.registry.find(str(block.get("name", "")))
            is_safe = False
            if tool is not None:
                try:
                    parsed = tool.input_schema.model_validate(block.get("input", {}))
                    is_safe = tool.is_concurrent_safe(parsed)
                except Exception:
                    is_safe = False

            if is_safe:
                current_safe_batch.append(block)
                continue

            if current_safe_batch:
                batches.append(current_safe_batch)
                current_safe_batch = []
            batches.append([block])

        if current_safe_batch:
            batches.append(current_safe_batch)
        return batches

    async def run_tools(
        self,
        tool_use_blocks: list[dict[str, Any]],
        context: ToolUseContext,
    ) -> AsyncGenerator[MessageUpdate, None]:
        for batch in self.partition_tool_calls(tool_use_blocks):
            if len(batch) == 1:
                yield await self._run_tool(batch[0], context)
                continue

            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def run_limited(block: dict[str, Any]) -> MessageUpdate:
                async with semaphore:
                    return await self._run_tool(block, context)

            tasks = [asyncio.create_task(run_limited(block)) for block in batch]
            try:
                for completed in asyncio.as_completed(tasks):
                    yield await completed
            finally:
                pending = [task for task in tasks if not task.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

    async def _run_tool(
        self,
        block: dict[str, Any],
        context: ToolUseContext,
    ) -> MessageUpdate:
        tool_name = str(block.get("name", ""))
        tool_use_id = str(block.get("id", ""))
        raw_input = block.get("input", {})

        span_context = (
            context.tracer.span("tool", {
                "tool_name": tool_name,
                "tool_call_id": tool_use_id,
            })
            if context.tracer is not None
            else nullcontext(None)
        )
        # Each concurrent call owns this exact span handle. We never search for
        # a "latest tool span", which could attach a result to a sibling call.
        with span_context as tool_span:
            tool = self.registry.find(tool_name)
            if tool is None:
                if tool_span is not None:
                    tool_span.fail(f"tool not found: {tool_name}")
                return MessageUpdate(message={
                    "role": "tool",
                    "tool_call_id": tool_use_id,
                    "content": f"Tool not found: {tool_name}",
                })

            if not isinstance(raw_input, dict):
                raw_input = {}
            result = await tool.execute(raw_input, context, self.permission_policy)
            if tool_span is not None:
                tool_span.add_attributes(
                    success=not result.is_error,
                    result_length=len(result.output),
                )
                if result.is_error:
                    # Tool output can contain file contents or shell stderr;
                    # record only the failure class, never the raw result.
                    tool_span.fail("tool execution returned an error")
            return MessageUpdate(
                message=tool.map_tool_result_to_block(result, tool_use_id),
            )
