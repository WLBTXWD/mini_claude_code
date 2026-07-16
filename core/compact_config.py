"""Centralized configuration for context compaction."""
from dataclasses import dataclass


@dataclass(frozen=True)
class CompactConfig:
    auto_compact_threshold: int = 80000  # legacy fallback when model not provided
    auto_compact_buffer: int = 13000
    preserve_last_n: int = 3  # kept for compatibility; _calculate_start_index is preferred
    keep_recent_tool_results: int = 20
    tool_result_clear_threshold_chars: int = 2000
    max_restore_files: int = 5
    max_restore_file_tokens: int = 5000
    max_restore_total_tokens: int = 50000
    max_consecutive_failures: int = 3
    max_ptl_retries: int = 3
    min_preserve_tokens: int = 10000
    max_preserve_tokens: int = 40000
    min_preserve_text_messages: int = 5


DEFAULT_COMPACT_CONFIG = CompactConfig()
