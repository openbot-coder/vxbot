"""L1 预算：上下文唯一的 token 口径。

历史大小、压缩预算、触发阈值一律用 token；禁止再混用「字符 / 4」。
中文约 1 token/字，拉丁约 4 字符/token——用统一估算，避免中文历史
「字符已满、token 仍超」的空转压缩。
"""

from __future__ import annotations

import re

from pydantic_ai.messages import ModelMessage

# 默认上下文窗口（常见模型）；可被 config.context_window 覆盖
DEFAULT_CONTEXT_WINDOW = 128_000
# 压缩目标：窗口的 35%
DEFAULT_TARGET_FRACTION = 0.35
# 触发阈值：窗口的 85%
DEFAULT_TRIGGER_FRACTION = 0.85

_CJK_RE = re.compile(r"[⺀-鿿豈-﫿＀-￯　-〿]")


def text_of(messages: list[ModelMessage]) -> str:
    parts: list[str] = []
    for m in messages:
        for part in m.parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                parts.append(content)
            elif content is not None:
                parts.append(str(content))
            args = getattr(part, "args", None)
            if args is not None:
                parts.append(str(args))
    return "".join(parts)


def estimate_tokens(messages: list[ModelMessage]) -> int:
    """历史 token 估算（CJK 加权；可走框架 estimate_text_tokens）。"""
    text = text_of(messages)
    if not text:
        return 0
    try:
        from pydantic_ai._token_estimate import estimate_text_tokens

        return max(1, int(estimate_text_tokens(text)))
    except Exception:  # pragma: no cover - 框架内部 API 不可用
        cjk = len(_CJK_RE.findall(text))
        ascii_len = len(text) - cjk
        return max(1, ascii_len // 4 + cjk)


def visible_messages(messages: list[ModelMessage]) -> list[ModelMessage]:
    """模型实际可见窗口：最新 CompactionPart 之后（框架 post_compaction_window 同口径）。

    会话库是 append-only，load 回来会包含大量压缩前的旧消息；模型侧发送时只保留
    最新 CompactionPart 起的窗口。估算/触发/压缩都必须基于这个窗口，否则会把
    「已压缩掉的旧历史」重复计入，导致每个新任务首轮就误触发压缩。
    """
    try:
        from pydantic_ai.messages import post_compaction_window

        return list(post_compaction_window(messages))
    except Exception:  # pragma: no cover - 框架内部 API 不可用
        return list(messages)


def compact_budget(window: int, target_fraction: float = DEFAULT_TARGET_FRACTION) -> int:
    """压缩预算（token）。"""
    return max(1_000, int(window * target_fraction))


def trigger_threshold(window: int, fraction: float = DEFAULT_TRIGGER_FRACTION) -> int:
    """触发压缩的 token 阈值。"""
    return max(1, int(window * fraction))
