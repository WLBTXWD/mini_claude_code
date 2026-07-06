"""Centralized configuration for context compaction."""
from dataclasses import dataclass


@dataclass(frozen=True)
class CompactConfig:
    auto_compact_threshold: int = 80000
    auto_compact_buffer: int = 13000
    preserve_last_n: int = 3
    keep_recent_tool_results: int = 20
    tool_result_clear_threshold_chars: int = 2000
    max_restore_files: int = 10
    max_restore_file_tokens: int = 5000
    max_consecutive_failures: int = 3


DEFAULT_COMPACT_CONFIG = CompactConfig()
