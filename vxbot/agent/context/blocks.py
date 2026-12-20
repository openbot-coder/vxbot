"""L3a 切块：安全切口，工具 call/return 配对原子。"""

from __future__ import annotations

from pydantic_ai.messages import ModelMessage, ToolCallPart, ToolReturnPart

from .transforms import has_tool_returns, is_index_injection, starts_user_turn

TAIL_MAX_BLOCKS = 2
TAIL_MAX_CHARS = 60_000


def is_exchange_block(block: list[ModelMessage]) -> bool:
    """纯工具交换块（无 user 消息、含调用/结果）：尾部恒保留。"""
    has_pair = any(isinstance(p, (ToolCallPart, ToolReturnPart)) for m in block for p in m.parts)
    return has_pair and not any(starts_user_turn(m) for m in block)


def split_blocks(messages: list[ModelMessage]) -> list[list[ModelMessage]]:
    """按安全切口分块。

    - 未答工具调用与其结果不拆散（配对原子）；
    - user 新回合强制开块：孤儿 tool_call_id 不应焊死其后全部历史。
    """
    blocks: list[list[ModelMessage]] = []
    current: list[ModelMessage] = []
    open_ids: set[str] = set()
    for msg in messages:
        if current and not has_tool_returns(msg) and (not open_ids or starts_user_turn(msg)):
            if all(is_index_injection(m) for m in current):
                # 头部只有 memory-index 注入：并入随后的对话块，不单独成 head
                pass
            else:
                blocks.append(current)
                current = []
                if open_ids and starts_user_turn(msg):
                    open_ids.clear()
        current.append(msg)
        for part in msg.parts:
            if isinstance(part, ToolCallPart):
                open_ids.add(part.tool_call_id)
            elif isinstance(part, ToolReturnPart):
                open_ids.discard(part.tool_call_id)
    if current:
        blocks.append(current)
    return blocks
