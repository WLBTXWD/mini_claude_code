"""
Agent Loop 核心 (对应 src/query.ts)

这是整个系统的"心脏"：turn-based 的无限循环
while True:
  1. 预处理(压缩检查)
  2. 调用模型(流式)
  3. 如果 tool_use → 执行工具 → continue
  4. 如果纯文本 → 返回结果

基于 AsyncGenerator 模式，yield 中间事件，return 最终状态。
"""
import json
import time
import uuid as uuid_mod
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Literal, Optional

from tools.orchestrator import ToolOrchestrator
from tools.base import ToolUseContext
from tools.permissions import PermissionPolicy
from tools.registry import ToolRegistry, create_default_registry
from .compact import ContextCompactor
from .query_config import QueryConfig
from .prompt_manager import PromptManager
from state.session import SessionState, get_session
from history.store import HistoryStore
from observability import LocalTracer


@dataclass
class AgentResult:
    """Agent 执行结果 (对应 Terminal)"""
    reason: Literal[
        "completed",
        "max_turns",
        "user_interrupted",
        "prompt_too_long",
        "model_error",
    ]
    error: Optional[str] = None
    turn_count: int = 0
    total_output: str = ""


@dataclass
class AgentState:
    """单轮迭代的不可变状态 (对应 query.ts 的 State)"""
    messages: list[dict[str, Any]] = field(default_factory=list)
    turn_count: int = 0
    total_output: str = ""
    tool_call_count: int = 0


@dataclass
class ModelTurn:
    """Normalized result accumulated from one model stream."""
    content: str = ""
    thinking: str = ""
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    final_event: dict[str, Any] | None = None


class AgentLoop:
    """
    Agent 主循环 (对应 query() 函数)

    核心特征:
    - AsyncGenerator: yield 进度事件，return 最终结果
    - while True 循环：工具调用后自动 continue
    - 压缩集成：token 超限时自动压缩
    - 流式模型调用：实时输出 to 用户
    """

    def __init__(
        self,
        llm_client: Any,
        history_store: HistoryStore | None = None,
        prompt_manager: PromptManager | None = None,
        session: SessionState | None = None,
        tool_registry: ToolRegistry | None = None,
        permission_policy: PermissionPolicy | None = None,
        tracer: LocalTracer | None = None,
    ):
        self.llm = llm_client
        self.tool_registry = tool_registry or create_default_registry()
        self.permission_policy = permission_policy or PermissionPolicy()
        # Explicit injection is the normal runtime path. The global fallback keeps
        # standalone AgentLoop usage compatible while callers migrate.
        self.session = session or get_session()
        self.tracer = tracer or LocalTracer(
            self.session.project_root or self.session.cwd or ".",
            self.session.session_id,
            enabled=False,
        )
        self._compact_failures = [self.session.compact_consecutive_failures]
        self.compactor = ContextCompactor(
            model=self.session.model,
            external_failure_counter=self._compact_failures,
        )
        self.history = history_store
        self.prompt_manager = prompt_manager or PromptManager.from_session(self.session)
        self.read_file_state: dict[str, Any] = {}
        self._wrote_context = False

    async def run(
        self,
        user_message: str,
        initial_messages: list[dict[str, Any]] | None = None,
        system_prompt_override: str | None = None,
        tool_filter: list[str] | None = None,
        max_turns_override: int | None = None,
    ) -> AsyncGenerator[Any, None]:
        """
        运行 Agent 循环

        Python 限制：async generator 不能 return value。
        因此最终结果通过 yield AgentResult(...) 返回，然后 bare return 退出。

        initial_messages: 从历史 session 加载的消息列表 (用于 --resume)
        system_prompt_override: 子 agent 的 system prompt (None=使用主 agent 的)
        tool_filter: 子 agent 的工具白名单 (None=全部工具)
        max_turns_override: 子 agent 的最大轮数 (None=使用 session 默认值)

        用法:
            async for event in agent.run("帮我写一个函数"):
                if isinstance(event, AgentResult):
                    print(f"Done: {event.reason}")
                    break
                elif isinstance(event, dict):
                    ...
        """
        max_turns = max_turns_override if max_turns_override is not None else self.session.max_turns
        is_subagent = system_prompt_override is not None
        system_prompt = system_prompt_override or self.prompt_manager.system_prompt

        config = QueryConfig(
            session_id=self.session.session_id,
            model=self.session.model,
            max_turns=max_turns,
            auto_compact_enabled=self.session.auto_compact_enabled and not is_subagent,
        )
        active_registry = self.tool_registry.select(tool_filter)
        orchestrator = ToolOrchestrator(
            active_registry,
            self.permission_policy,
        )
        tool_schemas = active_registry.schemas()

        # 初始状态
        if initial_messages:
            state = AgentState(
                messages=initial_messages + [{"role": "user", "content": user_message}],
            )
        else:
            state = AgentState(
                messages=[{"role": "user", "content": user_message}],
            )

        # 记录用户消息到历史
        if self.history:
            self.history.write_user_message(
                content=user_message,
                session_id=config.session_id,
            )

        while True:
            # Inject completed background task notifications (main agent only)
            if not is_subagent:
                from agents.runner import drain_task_notifications
                for notification in drain_task_notifications():
                    state.messages.append(notification)
                    if self.history:
                        self.history.write_user_message(
                            content=f"[Task Notification] {notification.get('content', '')[:200]}",
                            session_id=config.session_id,
                        )

            # ================================================
            # 1. 预处理：microcompact + 自动压缩检查
            # ================================================
            if config.auto_compact_enabled:
                messages_for_model = self._prepare_model_messages(state, is_subagent)
                before_micro_tokens = self.compactor.estimate_request_tokens(
                    messages_for_model,
                    system_prompt,
                    tool_schemas,
                )
                microcompacted, cleared_tools = self.compactor.microcompact_tool_results(state.messages)
                if cleared_tools:
                    state.messages = microcompacted
                    messages_for_model = self._prepare_model_messages(state, is_subagent)
                    after_micro_tokens = self.compactor.estimate_request_tokens(
                        messages_for_model,
                        system_prompt,
                        tool_schemas,
                    )
                    yield {
                        "type": "compact",
                        "message": (
                            "Context microcompacted "
                            f"({cleared_tools} old tool result(s) cleared, "
                            f"~{max(0, before_micro_tokens - after_micro_tokens)} tokens saved)"
                        ),
                        "cleared_tool_results": cleared_tools,
                    }

                messages_for_model = self._prepare_model_messages(state, is_subagent)
                if self.compactor.should_auto_compact_request(
                    messages_for_model,
                    system_prompt,
                    tool_schemas,
                    query_source=config.query_source,
                ):
                    pre_count = len(state.messages)
                    pre_tokens = self.compactor.estimate_request_tokens(
                        messages_for_model,
                        system_prompt,
                        tool_schemas,
                    )

                    async def compact_llm_call(messages: list[dict[str, Any]]) -> dict[str, Any]:
                        with self.tracer.span("model.compact", {
                            "model": self.session.model,
                            "message_count": len(messages),
                        }) as model_span:
                            response = await self.llm.chat_completion(
                                messages=messages,
                                system_prompt="You summarize coding-agent conversations for context compaction.",
                                tools=None,
                                max_tokens=min(config.max_output_tokens, 16000),
                                temperature=0.2,
                            )
                            model_span.add_attributes(
                                output_length=len(str(response.get("content", "")))
                            )
                            return response

                    # Compaction is a distinct model operation; keeping its span
                    # separate prevents it from being mistaken for the user query.
                    with self.tracer.span("compact", {
                        "pre_message_count": len(state.messages),
                        "pre_tokens": pre_tokens,
                    }) as compact_span:
                        compact_result = await self.compactor.compact_with_llm_to_messages(
                            state.messages,
                            compact_llm_call,
                            self.read_file_state,
                        )
                        if compact_result:
                            compact_span.add_attributes(
                                post_message_count=len(compact_result[0]),
                                success=True,
                            )
                        else:
                            compact_span.add_attributes(success=False)
                    if compact_result:
                        state.messages, result = compact_result
                        if self.history:
                            self.history.write_compact_boundary(
                                messages=state.messages,
                                session_id=config.session_id,
                                metadata={
                                    "pre_message_count": result.pre_compact_message_count,
                                    "post_message_count": result.post_compact_message_count,
                                },
                            )
                            self._flush_history(config.session_id)
                        post_messages_for_model = self._prepare_model_messages(state, is_subagent)
                        result.pre_compact_token_count = pre_tokens
                        result.post_compact_token_count = self.compactor.estimate_request_tokens(
                            post_messages_for_model,
                            system_prompt,
                            tool_schemas,
                        )
                        yield {
                            "type": "compact",
                            "message": (
                                "Context automatically compacted "
                                f"({result.pre_compact_message_count} -> "
                                f"{result.post_compact_message_count} messages, "
                                f"restored {result.restored_file_count} file context(s))"
                            ),
                            "pre_message_count": result.pre_compact_message_count,
                            "post_message_count": result.post_compact_message_count,
                            "pre_tokens": result.pre_compact_token_count,
                            "post_tokens": result.post_compact_token_count,
                            "restored_file_count": result.restored_file_count,
                        }
                    else:
                        yield {
                            "type": "compact",
                            "message": (
                                "Context compaction skipped "
                                f"(summary failed, {self.compactor.consecutive_failures}/"
                                f"{self.compactor.max_consecutive_failures} failures)"
                            ),
                            "pre_message_count": pre_count,
                        }

                # Blocking limit & warning check (after compact attempt)
                messages_for_model = self._prepare_model_messages(state, is_subagent)
                post_compact_tokens = self.compactor.estimate_request_tokens(
                    messages_for_model,
                    system_prompt,
                    tool_schemas,
                )
                if self.compactor.is_blocking(post_compact_tokens):
                    if self.history:
                        self._flush_history(config.session_id)
                    # Sync failures back to session before exit
                    self.session.compact_consecutive_failures = self._compact_failures[0]
                    yield AgentResult(
                        reason="prompt_too_long",
                        turn_count=state.turn_count,
                    )
                    return
                elif self.compactor.is_warning(post_compact_tokens):
                    yield {
                        "type": "warning",
                        "message": (
                            f"Context approaching limit (~{post_compact_tokens} tokens). "
                            "Consider starting a new session."
                        ),
                    }

            # ================================================
            # 2. 调用模型 (流式)
            # ================================================
            messages_for_model = self._prepare_model_messages(state, is_subagent)
            if self.history and not is_subagent and not self._wrote_context:
                self.history.write_system_prompt(
                    system_prompt,
                    session_id=config.session_id,
                )
                for context_message in self._get_prepended_context_messages(
                    messages_for_model,
                    state.messages,
                ):
                    self.history.write_user_context_message(
                        str(context_message.get("content", "")),
                        session_id=config.session_id,
                    )
                self._wrote_context = True

            model_turn = ModelTurn()
            async for stream_event in self._consume_model_stream(
                model_turn,
                messages_for_model,
                system_prompt,
                tool_schemas,
                config.max_output_tokens,
            ):
                yield stream_event

            final_event = model_turn.final_event
            tool_call_blocks = model_turn.tool_calls

            if final_event is None:
                if self.history:
                    self._flush_history(config.session_id)
                self.session.compact_consecutive_failures = self._compact_failures[0]
                yield AgentResult(reason="model_error", error="No response from model")
                return

            # 更新 token 计数
            usage = final_event.get("usage", {})
            input_tokens = usage.get("input_tokens", 0)
            output_tokens = usage.get("output_tokens", 0)
            if input_tokens:
                self.session.total_input_tokens += input_tokens
            if output_tokens:
                self.session.total_output_tokens += output_tokens

            # Anchored token estimation: use real API usage as calibration point
            model_msg_count = len(messages_for_model)
            if input_tokens > 0 and model_msg_count > 0:
                self.compactor.set_token_anchor(input_tokens, model_msg_count)

            content_blocks = self._build_content_blocks(model_turn)

            # 记录 assistant blocks 到历史
            assistant_entries = self._persist_assistant(
                content_blocks,
                final_event,
                config,
                usage,
            )

            # 添加到消息历史
            assistant_content = model_turn.content
            if tool_call_blocks:
                state.messages.append(self._build_assistant_message(model_turn))

                # ================================================
                # 3. 执行工具
                # ================================================
                context = ToolUseContext(
                    session_id=config.session_id,
                    cwd=self.session.cwd,
                    read_file_state=self.read_file_state,
                    llm_client=self.llm,
                    session=self.session,
                    tool_registry=active_registry,
                    permission_policy=self.permission_policy,
                    tracer=self.tracer,
                )

                async for tool_event in self._execute_tool_calls(
                    orchestrator,
                    tool_call_blocks,
                    context,
                    state,
                    assistant_entries,
                    config.session_id,
                ):
                    yield tool_event

                state.turn_count += 1
                state.tool_call_count += len(tool_call_blocks)
                yield {"type": "turn_complete", "turn": state.turn_count}

                # 检查 max_turns
                if state.turn_count >= max_turns:
                    if self.history:
                        self._flush_history(config.session_id)
                    self.session.compact_consecutive_failures = self._compact_failures[0]
                    yield AgentResult(
                        reason="max_turns",
                        turn_count=state.turn_count,
                    )
                    return

                # continue 下一轮
                continue

            else:
                # ================================================
                # 4. 无工具调用 → 纯文本响应 → 完成
                # ================================================
                state.messages.append({
                    "role": "assistant",
                    "content": assistant_content,
                })
                state.turn_count += 1
                state.total_output = assistant_content

                self.session.total_turns += state.turn_count

                if self.history:
                    self._flush_history(config.session_id)
                self.session.compact_consecutive_failures = self._compact_failures[0]
                yield AgentResult(
                    reason="completed",
                    turn_count=state.turn_count,
                    total_output=assistant_content,
                )
                return

    def _prepare_model_messages(
        self,
        state: AgentState,
        is_subagent: bool,
    ) -> list[dict[str, Any]]:
        messages = (
            state.messages
            if is_subagent
            else self.prompt_manager.prepend_user_context(state.messages)
        )
        allowed_keys = {"role", "content", "name", "tool_calls", "tool_call_id"}
        return [
            {key: value for key, value in message.items() if key in allowed_keys}
            for message in messages
        ]

    async def _consume_model_stream(
        self,
        turn: ModelTurn,
        messages: list[dict[str, Any]],
        system_prompt: str,
        tool_schemas: list[dict[str, Any]],
        max_tokens: int,
    ) -> AsyncGenerator[dict[str, Any], None]:
        with self.tracer.span("model.request", {
            "model": self.session.model,
            "message_count": len(messages),
            "tool_schema_count": len(tool_schemas),
        }) as model_span:
            first_token_at: float | None = None
            started_at = time.perf_counter()
            async for event in self.llm.chat_completion_stream(
                messages=messages,
                system_prompt=system_prompt,
                tools=tool_schemas,
                max_tokens=max_tokens,
            ):
                event_type = event.get("type")
                if event_type in {"thinking_delta", "text_delta"} and first_token_at is None:
                    first_token_at = time.perf_counter()
                if event_type == "thinking_delta":
                    turn.thinking += str(event.get("text", ""))
                    yield {"type": "thinking", "content": event.get("text", "")}
                elif event_type == "text_delta":
                    yield {"type": "text", "content": event.get("text", "")}
                elif event_type == "final":
                    turn.final_event = event
                    turn.content = str(event.get("content", ""))
                    turn.thinking = str(event.get("thinking", turn.thinking))
                    calls = event.get("tool_calls", [])
                    turn.tool_calls = calls if isinstance(calls, list) else []
                    usage = event.get("usage", {})
                    model_span.add_attributes(
                        input_tokens=usage.get("input_tokens", 0),
                        output_tokens=usage.get("output_tokens", 0),
                        has_tool_calls=bool(turn.tool_calls),
                        output_length=len(turn.content),
                    )
            if first_token_at is not None:
                model_span.add_attributes(
                    ttft_ms=round((first_token_at - started_at) * 1000, 3)
                )
            if turn.final_event is None:
                model_span.fail("model stream ended without a final event")

    def _build_content_blocks(self, turn: ModelTurn) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        if turn.thinking:
            blocks.append({
                "type": "thinking",
                "thinking": turn.thinking,
                "signature": str(uuid_mod.uuid4()),
            })
        if turn.content:
            blocks.append({"type": "text", "text": turn.content})
        blocks.extend({
            "type": "tool_use",
            "id": call["id"],
            "name": call["name"],
            "input": call["input"],
        } for call in turn.tool_calls)
        return blocks

    def _build_assistant_message(self, turn: ModelTurn) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": turn.content or None,
            "tool_calls": [
                {
                    "id": call["id"],
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": json.dumps(call["input"]),
                    },
                }
                for call in turn.tool_calls
            ],
        }

    def _persist_assistant(
        self,
        content_blocks: list[dict[str, Any]],
        final_event: dict[str, Any],
        config: QueryConfig,
        usage: dict[str, Any],
    ) -> list[Any]:
        if not self.history or not content_blocks:
            return []
        return self.history.write_assistant_blocks(
            message_id=str(uuid_mod.uuid4()),
            model=final_event.get("model", config.model),
            content_blocks=content_blocks,
            usage=usage,
            stop_reason=final_event.get("stop_reason", "end_turn") or "end_turn",
            session_id=config.session_id,
        )

    async def _execute_tool_calls(
        self,
        orchestrator: ToolOrchestrator,
        tool_calls: list[dict[str, Any]],
        context: ToolUseContext,
        state: AgentState,
        assistant_entries: list[Any],
        session_id: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        yield {
            "type": "tool_execution_start",
            "count": len(tool_calls),
            "tool_calls": tool_calls,
        }
        source_uuid = assistant_entries[-1].uuid if assistant_entries else ""
        async for update in orchestrator.run_tools(tool_calls, context):
            if not update.message:
                continue
            state.messages.append(update.message)
            if self.history:
                self.history.write_tool_result(
                    tool_use_id=update.message.get("tool_call_id", ""),
                    result_content=str(update.message.get("content", "")),
                    assistant_uuid=source_uuid,
                    session_id=session_id,
                )
            yield {"type": "tool_result", "message": update.message}

    def _flush_history(self, session_id: str) -> None:
        if not self.history:
            return
        with self.tracer.span("history.flush", {"session_id": session_id}):
            self.history.flush(session_id)

    def _get_prepended_context_messages(
        self,
        messages_for_model: list[dict[str, Any]],
        state_messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Return user-context messages prepended before the real conversation."""
        extra_count = len(messages_for_model) - len(state_messages)
        if extra_count <= 0:
            return []
        return [
            msg for msg in messages_for_model[:extra_count]
            if msg.get("role") == "user" and isinstance(msg.get("content"), str)
        ]

