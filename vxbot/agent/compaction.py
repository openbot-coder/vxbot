"""v0.5.0 上下文裁剪：compact_messages（user turn 边界切口）与 CompactionResult 组装。

方案见 docs/v0.5.0-upgrade-plan.md §3：
- 切口只落 user turn 边界，且不拆 assistant 工具调用与其结果（配对主动保证）；
- 中间被省略的历史以一条 CompactionPart 摘要替代（`<pyai:conversation_summary>`）；
- 框架每次请求前自动 repair 兜底（孤儿结果删除、未答调用补 interrupted）。
"""

from __future__ import annotations

from pydantic_ai.capabilities import CompactionRequest, CompactionResult
from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage

SUMMARY_TEMPLATE = "[已省略 {omitted} 条历史消息以控制上下文。]"


def _starts_user_turn(msg: ModelMessage) -> bool:
    return isinstance(msg, ModelRequest) and any(isinstance(p, UserPromptPart) for p in msg.parts)


def _has_tool_returns(msg: ModelMessage) -> bool:
    return isinstance(msg, ModelRequest) and any(isinstance(p, ToolReturnPart) for p in msg.parts)


def _is_exchange_block(block: list[ModelMessage]) -> bool:
    """纯工具交换块（无 user 消息、含调用/结果）：尾部恒保留。"""
    has_pair = any(isinstance(p, (ToolCallPart, ToolReturnPart)) for m in block for p in m.parts)
    return has_pair and not any(_starts_user_turn(m) for m in block)


def split_blocks(messages: list[ModelMessage]) -> list[list[ModelMessage]]:
    """按安全切口分块：未答工具调用与其结果不拆散（配对原子）。"""
    blocks: list[list[ModelMessage]] = []
    current: list[ModelMessage] = []
    open_ids: set[str] = set()
    for msg in messages:
        if current and not open_ids and not _has_tool_returns(msg):
            blocks.append(current)
            current = []
        current.append(msg)
        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                open_ids.add(part.tool_call_id)
            elif isinstance(part, ToolReturnPart):
                open_ids.discard(part.tool_call_id)
    if current:
        blocks.append(current)
    return blocks


def _size(messages: list[ModelMessage]) -> int:
    """按内容字符计预算（content + 工具参数），与 v0.4 prune 的预算口径一致。"""
    return sum(
        len(str(getattr(part, "content", "") or "")) + len(str(getattr(part, "args", "") or ""))
        for m in messages
        for part in m.parts
    )


def compact_messages(messages: list[ModelMessage], limit: int) -> tuple[list[ModelMessage], CompactionPart | None]:
    """保头部块 + 尽量多的最近块，中间以 CompactionPart 摘要替代。

    返回 (新历史, 摘要 part)；无需裁剪时 part 为 None、历史原样返回。
    最后一个块（含正在回答的请求）恒保留。
    """
    if _size(messages) <= limit:
        return list(messages), None
    blocks = split_blocks(messages)
    if len(blocks) <= 2:
        return list(messages), None
    head, rest = blocks[0], blocks[1:]
    overhead = len(SUMMARY_TEMPLATE.format(omitted=0)) + 32
    # 尾部恒保留：最后一块（含正在回答的请求）+ 紧邻其前的纯工具交换块
    tail_count = 1
    while tail_count < len(rest) and _is_exchange_block(rest[-tail_count - 1]):
        tail_count += 1
    tail = rest[-tail_count:]
    middle = rest[:-tail_count]
    added: list[list[ModelMessage]] = []
    used = _size(head) + sum(_size(b) for b in tail) + overhead
    for block in reversed(middle):
        cost = _size(block)
        if used + cost > limit:
            break
        added.append(block)
        used += cost
    added.reverse()
    omitted = middle[: len(middle) - len(added)]
    if not omitted:
        return list(messages), None
    part = CompactionPart(content=SUMMARY_TEMPLATE.format(omitted=sum(len(b) for b in omitted)))
    return [*head, ModelRequest(parts=[part]), *sum(added + tail, [])], part


def make_compaction_result(
    request: CompactionRequest,
    limit: int,
    extra: ModelMessage | None = None,
) -> CompactionResult | None:
    """把 compact_messages 的产物包装成 CompactionResult。

    extra（memory 注入）插在摘要之后、保留尾部之前：compaction 在前、memory 在后。
    """
    messages, part = compact_messages(request.messages, limit)
    if part is None:
        return None
    summary_index = next(i for i, m in enumerate(messages) if any(p is part for p in m.parts))
    kept_from = summary_index + 1
    if extra is not None:
        messages = messages[:kept_from] + [extra] + messages[kept_from:]
        kept_from += 1
    return CompactionResult(
        messages=messages,
        part=part,
        handler="vxbot.compact",
        usage=RequestUsage(),
        kept_from=kept_from,
    )
