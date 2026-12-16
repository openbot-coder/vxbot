"""L4 触发：何时请求压缩（真实用量优先，估算兜底）。"""

from __future__ import annotations

import logging

from .budget import DEFAULT_TRIGGER_FRACTION, estimate_tokens, trigger_threshold, visible_messages

logger = logging.getLogger(__name__)


def should_compact(
    *,
    context_window_used: float | None,
    messages: list,
    window: int,
    fraction: float = DEFAULT_TRIGGER_FRACTION,
) -> tuple[bool, str]:
    """返回 (是否压缩, 原因)。真实占用优先于估算；估算只看模型可见窗口。"""
    threshold = trigger_threshold(window, fraction)
    if context_window_used is not None and context_window_used >= fraction:
        return True, f"real_usage={context_window_used:.2f}"
    est = estimate_tokens(visible_messages(messages)) if messages else 0
    if est >= threshold:
        return True, f"estimate={est}"
    return False, ""
