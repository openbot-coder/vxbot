"""上下文层：L1 预算 / L2 变形 / L3 压缩 / L4 触发。

依赖方向：budget ← transforms/blocks ← compact ← pipeline/triggers。
会话库只追加，压缩不回写。
"""

from .budget import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_TARGET_FRACTION,
    DEFAULT_TRIGGER_FRACTION,
    compact_budget,
    estimate_tokens,
    trigger_threshold,
    visible_messages,
)
from .compact import (
    SUMMARY_INSTRUCTIONS,
    SUMMARY_TEMPLATE,
    compact_messages,
    make_compaction_result,
    summarize_omitted,
)
from .pipeline import make_context_processor, make_index_injector, truncate_by_rounds
from .stats import read_stats, record_stat
from .transforms import (
    clamp_oversized,
    clear_old_tool_results,
    deduplicate_file_reads,
    prepare_for_compact,
)
from .triggers import should_compact

__all__ = [
    "DEFAULT_CONTEXT_WINDOW",
    "DEFAULT_TARGET_FRACTION",
    "DEFAULT_TRIGGER_FRACTION",
    "SUMMARY_INSTRUCTIONS",
    "SUMMARY_TEMPLATE",
    "clamp_oversized",
    "clear_old_tool_results",
    "compact_budget",
    "compact_messages",
    "deduplicate_file_reads",
    "estimate_tokens",
    "make_compaction_result",
    "make_context_processor",
    "make_index_injector",
    "prepare_for_compact",
    "read_stats",
    "record_stat",
    "should_compact",
    "summarize_omitted",
    "trigger_threshold",
    "truncate_by_rounds",
    "visible_messages",
]
