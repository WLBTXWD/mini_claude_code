"""
Context compaction (corresponding to src/services/compact/compact.ts + autoCompact.ts)

Auto-detects token overflow and generates summary-based compaction.
"""
from dataclasses import dataclass
import json
import math
from typing import Any, Awaitable, Callable, Optional

from .compact_config import DEFAULT_COMPACT_CONFIG, CompactConfig


# ---------------------------------------------------------------------------
# Model context window lookup
# ---------------------------------------------------------------------------
_MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-sonnet-4-6": 200_000,
    "claude-sonnet-4-5": 200_000,
    "claude-opus-4-6": 200_000,
    "claude-opus-4-5": 200_000,
    "claude-haiku-4-5": 200_000,
    "claude-3-opus": 128_000,
    "claude-3-sonnet": 128_000,
    "claude-3-haiku": 128_000,
}
_DEFAULT_WINDOW = 200_000
_DEFAULT_MAX_OUTPUT = 20_000


def get_context_window_for_model(model: str) -> int:
    """Return the context window size for a given model name."""
    for key, window in _MODEL_CONTEXT_WINDOWS.items():
        if key in model.lower():
            return window
    return _DEFAULT_WINDOW


def get_max_output_tokens(model: str) -> int:
    """Return max output tokens for a model (simplified)."""
    return _DEFAULT_MAX_OUTPUT


def calculate_effective_window(model: str | None) -> int:
    """effectiveWindow = context_window - min(max_output, 20_000)"""
    if model is None:
        return _DEFAULT_WINDOW - _DEFAULT_MAX_OUTPUT
    return get_context_window_for_model(model) - min(get_max_output_tokens(model), 20_000)


def calculate_auto_compact_threshold(model: str | None) -> int:
    """autoCompactThreshold = effectiveWindow - 13_000"""
    return calculate_effective_window(model) - 13_000


def calculate_blocking_limit(model: str | None) -> int:
    """blockingLimit = effectiveWindow - 3_000"""
    return calculate_effective_window(model) - 3_000


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------
@dataclass
class CompactResult:
    """Compaction result"""
    summary: str
    pre_compact_message_count: int
    post_compact_message_count: int
    pre_compact_token_count: int = 0
    post_compact_token_count: int = 0
    restored_file_count: int = 0


# ---------------------------------------------------------------------------
# Compaction prompt
# ---------------------------------------------------------------------------
COMPACT_PROMPT = """You are a conversation summarizer. DO NOT use tools. Your only job is to read the conversation below and produce a structured summary.

Summarize the following conversation between an AI agent and a user.

<analysis>
Think about what's important to preserve for continuing the work.
</analysis>

<summary>
1. Primary Request and Intent: [The user's original request and overall goal]
2. Key Technical Concepts: [Important technical concepts, libraries, patterns]
3. Files and Code Sections: [Files that were read, edited, or written]
4. Errors and fixes: [Errors encountered and how they were fixed]
5. Problem Solving: [Problems solved and how]
6. All user messages: [Every message the user sent]
7. Pending Tasks: [Tasks not yet completed]
8. Current Work: [What was being done when conversation was cut]
9. Optional Next Step: [A single suggested next action]
</summary>

REMINDER: DO NOT use tools. Only output the summary above."""


OLD_TOOL_RESULT_CLEARED = "[Old tool result content cleared]"


# ---------------------------------------------------------------------------
# Token estimation helpers
# ---------------------------------------------------------------------------
def _rough_tokens(text: str) -> int:
    """Conservative rough token estimate."""
    return max(1, len(text) // 3) if text else 0


def _is_prompt_too_long_error(error: Any) -> bool:
    """Detect if an error indicates the prompt was too long."""
    if error is None:
        return False
    msg = str(error).lower()
    return any(kw in msg for kw in (
        "prompt_too_long",
        "prompt is too long",
        "400",
        "context_length_exceeded",
        "reduce the length",
    ))


# ---------------------------------------------------------------------------
# ContextCompactor
# ---------------------------------------------------------------------------
class ContextCompactor:
    """Context compactor with dynamic thresholds, anchored estimation, and PTL retries."""

    def __init__(
        self,
        config: CompactConfig | None = None,
        model: str | None = None,
        auto_compact_threshold: int | None = None,
        auto_compact_buffer: int | None = None,
        preserve_last_n: int | None = None,
        keep_recent_tool_results: int | None = None,
        tool_result_clear_threshold_chars: int | None = None,
        max_restore_files: int | None = None,
        max_restore_file_tokens: int | None = None,
        external_failure_counter: list[int] | None = None,
    ):
        cfg = config or DEFAULT_COMPACT_CONFIG
        self.config = cfg
        self.model = model

        # Dynamic thresholds (when model is provided, calculate from context window)
        if model is not None and auto_compact_threshold is None:
            self.auto_compact_threshold = calculate_auto_compact_threshold(model)
        else:
            self.auto_compact_threshold = auto_compact_threshold or cfg.auto_compact_threshold

        if model is not None:
            self.blocking_limit = calculate_blocking_limit(model)
            self.effective_window = calculate_effective_window(model)
        else:
            # Legacy: when model not provided, block at threshold + buffer*2
            self.blocking_limit = self.auto_compact_threshold + (cfg.auto_compact_buffer * 2)
            self.effective_window = self.blocking_limit + 3_000

        self.auto_compact_buffer = auto_compact_buffer if auto_compact_buffer is not None else cfg.auto_compact_buffer
        self.preserve_last_n = preserve_last_n or cfg.preserve_last_n
        self.keep_recent_tool_results = keep_recent_tool_results or cfg.keep_recent_tool_results
        self.tool_result_clear_threshold_chars = (
            tool_result_clear_threshold_chars or cfg.tool_result_clear_threshold_chars
        )
        self.max_restore_files = max_restore_files or cfg.max_restore_files
        self.max_restore_file_tokens = max_restore_file_tokens or cfg.max_restore_file_tokens
        self.max_restore_total_tokens = cfg.max_restore_total_tokens

        # Circuit breaker
        self.max_consecutive_failures = cfg.max_consecutive_failures
        self._external_failure_counter = external_failure_counter

        # Token anchor (set via set_token_anchor after each API call)
        self._anchor_input_tokens: int | None = None
        self._anchor_message_count: int = 0
        self._calibration_ratio: float = 1.0

    # ------------------------------------------------------------------
    # Circuit breaker helpers
    # ------------------------------------------------------------------
    @property
    def consecutive_failures(self) -> int:
        if self._external_failure_counter is not None:
            return self._external_failure_counter[0]
        return self._consecutive_failures_internal

    @consecutive_failures.setter
    def consecutive_failures(self, value: int):
        if self._external_failure_counter is not None:
            self._external_failure_counter[0] = value
        else:
            self._consecutive_failures_internal = value

    _consecutive_failures_internal: int = 0

    def is_circuit_open(self) -> bool:
        return self.consecutive_failures >= self.max_consecutive_failures

    # ------------------------------------------------------------------
    # Token anchoring
    # ------------------------------------------------------------------
    def set_token_anchor(self, input_tokens: int, message_count: int):
        """Set anchor from a real API usage response."""
        if input_tokens <= 0 or message_count <= 0:
            return
        self._anchor_input_tokens = input_tokens
        self._anchor_message_count = message_count
        # Calculate calibration ratio: real tokens / estimated tokens for anchor messages
        if self._anchor_message_count > 0:
            estimated = self._anchor_input_tokens / max(1, self._anchor_message_count)
            if estimated > 0:
                self._calibration_ratio = max(0.5, min(2.0, estimated / max(1, _rough_tokens("x") * 10)))

    def estimate_tokens(self, messages: list[dict[str, Any]]) -> int:
        """Rough token estimate (used as fallback when no anchor)."""
        return sum(self._estimate_message_tokens(msg) for msg in messages)

    def estimate_tokens_anchored(self, messages: list[dict[str, Any]]) -> int:
        """Anchored estimation: use last API usage as anchor + estimate new messages."""
        if self._anchor_input_tokens is None or self._anchor_message_count <= 0:
            return self.estimate_tokens(messages)

        msg_count = len(messages)
        if msg_count <= self._anchor_message_count:
            return self._anchor_input_tokens

        new_messages = messages[self._anchor_message_count:]
        new_estimate = self.estimate_tokens(new_messages)
        calibrated_new = int(new_estimate * self._calibration_ratio)
        return self._anchor_input_tokens + calibrated_new

    def estimate_request_tokens(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> int:
        """Estimate tokens for the full model request payload (anchored)."""
        total = self.estimate_tokens_anchored(messages)
        if system_prompt:
            total += _rough_tokens(system_prompt)
        if tools:
            total += _rough_tokens(json.dumps(tools, ensure_ascii=False))
        return total

    # ------------------------------------------------------------------
    # Threshold checks
    # ------------------------------------------------------------------
    def is_blocking(self, estimated_tokens: int) -> bool:
        """Check if estimated tokens exceed blocking limit."""
        return estimated_tokens >= self.blocking_limit

    def is_warning(self, estimated_tokens: int) -> bool:
        """Check if estimated tokens exceed warning threshold."""
        return estimated_tokens >= self.auto_compact_threshold

    def should_auto_compact(
        self,
        messages: list[dict[str, Any]],
        query_source: str = "user",
    ) -> bool:
        """Whether auto-compact should be triggered."""
        if self.is_circuit_open():
            return False
        if query_source == "compact" or query_source == "session_memory":
            return False

        estimated = self.estimate_tokens_anchored(messages)
        threshold = self.auto_compact_threshold - self.auto_compact_buffer
        return estimated > threshold

    def should_auto_compact_request(
        self,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        query_source: str = "user",
    ) -> bool:
        """Whether the full model request should be compacted."""
        if self.is_circuit_open():
            return False
        if query_source == "compact" or query_source == "session_memory":
            return False

        estimated = self.estimate_request_tokens(messages, system_prompt, tools)
        threshold = self.auto_compact_threshold - self.auto_compact_buffer
        return estimated > threshold

    # ------------------------------------------------------------------
    # Microcompact (tool result clearing)
    # ------------------------------------------------------------------
    def microcompact_tool_results(
        self,
        messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Clear older large tool results while preserving recent ones."""
        tool_indexes = [
            idx for idx, msg in enumerate(messages)
            if msg.get("role") == "tool"
        ]
        keep_indexes = set(tool_indexes[-self.keep_recent_tool_results:])
        cleared = 0
        compacted: list[dict[str, Any]] = []

        for idx, msg in enumerate(messages):
            if idx not in tool_indexes or idx in keep_indexes:
                compacted.append(msg)
                continue

            content = msg.get("content", "")
            if (
                isinstance(content, str)
                and content != OLD_TOOL_RESULT_CLEARED
                and len(content) >= self.tool_result_clear_threshold_chars
            ):
                next_msg = dict(msg)
                next_msg["content"] = OLD_TOOL_RESULT_CLEARED
                compacted.append(next_msg)
                cleared += 1
            else:
                compacted.append(msg)

        return compacted, cleared

    # ------------------------------------------------------------------
    # LLM-based compaction
    # ------------------------------------------------------------------
    async def compact_with_llm_to_messages(
        self,
        messages: list[dict[str, Any]],
        llm_call: Callable[[list[dict[str, Any]]], Awaitable[Any]],
        read_file_state: Optional[dict[str, Any]] = None,
    ) -> tuple[list[dict[str, Any]], CompactResult] | None:
        """Generate a compact summary and return model-ready post-compact messages.

        Includes PTL retry: on prompt-too-long errors, discards the oldest 1/4
        messages and retries up to max_ptl_retries times.
        """
        if self.is_circuit_open():
            return None
        if len(messages) <= self.preserve_last_n:
            return None

        pre_tokens = self.estimate_tokens_anchored(messages)

        # Use _calculate_start_index for smart preserve window
        start_index = self._calculate_start_index(messages)
        summary_input = messages[:start_index]
        recent_msgs = [dict(msg) for msg in messages[start_index:]]

        if len(summary_input) == 0:
            return None  # Nothing to summarize

        full_text = self._format_conversation(summary_input)
        compact_prompt = f"{COMPACT_PROMPT}\n\nConversation:\n{full_text}"

        # PTL retry loop
        retry_input = summary_input
        for attempt in range(self.config.max_ptl_retries):
            try:
                retry_text = self._format_conversation(retry_input)
                retry_prompt = f"{COMPACT_PROMPT}\n\nConversation:\n{retry_text}"

                response = await llm_call([
                    {"role": "user", "content": retry_prompt}
                ])
                summary = self._extract_summary(response)
                if not summary:
                    raise ValueError("Compaction returned an empty summary")

                compacted = [
                    self.create_summary_message(summary),
                    *self.create_file_restore_messages(read_file_state or {}),
                    *recent_msgs,
                ]
                self.consecutive_failures = 0
                result = CompactResult(
                    summary=summary,
                    pre_compact_message_count=len(messages),
                    post_compact_message_count=len(compacted),
                    pre_compact_token_count=pre_tokens,
                    post_compact_token_count=self.estimate_tokens_anchored(compacted),
                    restored_file_count=len(compacted) - 1 - len(recent_msgs),
                )
                return compacted, result

            except Exception as exc:
                if _is_prompt_too_long_error(exc):
                    # Discard oldest 1/4 messages and retry
                    discard = max(1, len(retry_input) // 4)
                    retry_input = retry_input[discard:]
                    if len(retry_input) == 0:
                        break
                    continue
                else:
                    self.consecutive_failures += 1
                    return None

        # All retries exhausted
        self.consecutive_failures += 1
        return None

    def compact_messages(
        self,
        messages: list[dict[str, Any]],
        preserve_last_n: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fallback placeholder compaction kept for compatibility."""
        preserve = preserve_last_n or self.preserve_last_n
        if len(messages) <= preserve + 10:
            return messages

        recent_msgs = messages[-preserve:]
        summary = (
            f"[Context compacted. Previous {len(messages) - preserve} "
            "messages summarized.]"
        )
        return [
            self.create_summary_message(summary),
            *recent_msgs,
        ]

    # ------------------------------------------------------------------
    # Smart preserve window calculation
    # ------------------------------------------------------------------
    def _calculate_start_index(self, messages: list[dict[str, Any]]) -> int:
        """Scan from the end to find the split point that:
        - Preserves at least `min_preserve_tokens` tokens
        - Preserves at least `min_preserve_text_messages` text-block messages
        - Does not exceed `max_preserve_tokens` tokens
        """
        total = len(messages)
        if total <= self.preserve_last_n:
            return 0

        accumulated = 0
        text_msg_count = 0
        start_idx = total

        for i in range(total - 1, -1, -1):
            msg = messages[i]
            msg_tokens = self._estimate_message_tokens(msg)
            accumulated += msg_tokens

            # Count messages that have text content (not pure tool results)
            role = msg.get("role", "")
            if role in ("user", "assistant"):
                content = msg.get("content", "")
                if content:
                    text_msg_count += 1

            start_idx = i

            # Stop conditions
            if accumulated >= self.config.max_preserve_tokens:
                # We've gone too far into history; back up one
                if i < total - 1:
                    start_idx = i + 1
                break
            if accumulated >= self.config.min_preserve_tokens and text_msg_count >= self.config.min_preserve_text_messages:
                break

        # Safety: ensure we don't split at 0 (nothing to summarize)
        if start_idx <= 0:
            start_idx = max(1, total - max(1, total // 2))

        return min(start_idx, total - 1)

    # ------------------------------------------------------------------
    # Conversation formatting
    # ------------------------------------------------------------------
    def _format_conversation(self, messages: list[dict[str, Any]]) -> str:
        conversation_text = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = self._stringify_content(msg.get("content", ""))
            if msg.get("role") == "tool":
                role = f"tool:{msg.get('tool_call_id', '')}"
            if msg.get("tool_calls"):
                content = (
                    f"{content}\nTool calls: "
                    f"{json.dumps(msg.get('tool_calls'), ensure_ascii=False)}"
                ).strip()
            conversation_text.append(f"[{role}]: {content}")
        return "\n\n".join(conversation_text[-80:])

    def _stringify_content(self, content: Any) -> str:
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    parts.append(str(block.get("text") or block.get("content") or block))
                else:
                    parts.append(str(block))
            return "\n".join(parts)
        if isinstance(content, dict):
            return json.dumps(content, ensure_ascii=False)
        return str(content)

    def _extract_summary(self, response: Any) -> str:
        if isinstance(response, str):
            return response.strip()
        if isinstance(response, dict):
            content = response.get("content", "")
            if isinstance(content, str):
                return content.strip()
        return str(response).strip() if response else ""

    # ------------------------------------------------------------------
    # Message creation
    # ------------------------------------------------------------------
    def create_summary_message(self, summary: str) -> dict[str, Any]:
        return {
            "role": "user",
            "content": f"<compact-boundary>\n<compact-summary>\n{summary}\n</compact-summary>\n</compact-boundary>",
            "_is_compact_boundary": True,
        }

    def create_file_restore_messages(
        self,
        read_file_state: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Create post-compact file context messages from recent Read tool state.

        Improvements over original:
        - max_restore_files: 10 → 5
        - Total token budget: max_restore_total_tokens
        - Dedup by path
        """
        if not read_file_state:
            return []

        items = sorted(
            read_file_state.items(),
            key=lambda item: item[1].get("timestamp", 0) if isinstance(item[1], dict) else 0,
            reverse=True,
        )

        messages = []
        total_tokens = 0
        processed_paths: set[str] = set()
        max_chars_per_file = self.max_restore_file_tokens * 3

        for path, state in items:
            if len(messages) >= self.max_restore_files:
                break
            if not isinstance(state, dict):
                continue
            if path in processed_paths:
                continue

            content = state.get("content") or state.get("content_preview") or ""
            if not content:
                continue

            # Truncate per-file
            if len(content) > max_chars_per_file:
                content = content[:max_chars_per_file] + "\n[File context truncated after compaction]"

            file_tokens = _rough_tokens(content)
            if total_tokens + file_tokens > self.max_restore_total_tokens:
                break

            processed_paths.add(path)
            total_tokens += file_tokens
            messages.append({
                "role": "user",
                "content": (
                    "<system-reminder>\n"
                    "Recent file context restored after compaction.\n"
                    f"File: {path}\n\n{content}\n"
                    "</system-reminder>"
                ),
            })

        return messages

    # ------------------------------------------------------------------
    # Per-message token estimation (internal)
    # ------------------------------------------------------------------
    def _estimate_message_tokens(self, msg: dict[str, Any]) -> int:
        total = _rough_tokens(str(msg.get("role", "")))
        total += self._estimate_content_tokens(msg.get("content", ""))

        if msg.get("role") == "tool":
            total += _rough_tokens(str(msg.get("tool_call_id", "")))

        for call in msg.get("tool_calls", []) or []:
            total += _rough_tokens(str(call.get("id", "")))
            function = call.get("function", {})
            total += _rough_tokens(str(function.get("name", "")))
            total += _rough_tokens(str(function.get("arguments", "")))

        return total

    def _estimate_content_tokens(self, content: Any) -> int:
        if content is None:
            return 0
        if isinstance(content, str):
            return _rough_tokens(content)
        if isinstance(content, list):
            total = 0
            for block in content:
                if isinstance(block, dict):
                    if "text" in block:
                        total += _rough_tokens(str(block.get("text", "")))
                    elif "content" in block:
                        total += self._estimate_content_tokens(block.get("content"))
                    else:
                        total += _rough_tokens(json.dumps(block, ensure_ascii=False))
                else:
                    total += _rough_tokens(str(block))
            return total
        if isinstance(content, dict):
            return _rough_tokens(json.dumps(content, ensure_ascii=False))
        return _rough_tokens(str(content))
