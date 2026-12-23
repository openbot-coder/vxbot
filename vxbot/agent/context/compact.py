"""L3b 压缩：保头尾 + 尽量多中段 + 摘要 part；自检「有进展即采纳」。"""

from __future__ import annotations

import logging
from typing import Any

from pydantic_ai.capabilities import CompactionResult
from pydantic_ai.messages import CompactionPart, ModelMessage, ModelRequest
from pydantic_ai.usage import RequestUsage

from .blocks import TAIL_MAX_BLOCKS, TAIL_MAX_CHARS, is_exchange_block, split_blocks
from .budget import estimate_tokens
from .transforms import HEAD_MAX_CHARS, clamp_oversized, clear_old_tool_results, prepare_for_compact

logger = logging.getLogger(__name__)

SUMMARY_TEMPLATE = (
    "[上下文已裁剪，省略 {omitted} 条历史消息。\n"
    "以下为固定栏目提示，请结合保留的历史继续任务：\n"
    "- 目标：见对话开头的原始任务\n"
    "- 已完成：见最近的工具结果与助手答复\n"
    "- 待办：根据当前进度自行判断剩余步骤\n"
    "- 关键决策：见保留的中间消息\n"
    "- 文件路径：见最近的工具输出与工作目录\n"
    "原始历史仍在会话库中，可用 bot-cli session-search 检索。]\n"
)

SUMMARY_INSTRUCTIONS = """你是上下文压缩器。下面是即将被省略的历史片段，请只输出事实，不要解释。
严格按以下栏目输出（每栏一行，无内容写「无」）：
目标：
约束：
已完成：
待办：
关键决策：
文件路径：
未完成命令：
"""


def compact_messages(
    messages: list[ModelMessage], limit: int, omitted_text: str | None = None
) -> tuple[list[ModelMessage], CompactionPart | None]:
    """`limit` 为 token 预算。无需裁剪时 part 为 None。"""
    if estimate_tokens(messages) <= limit:
        return list(messages), None
    blocks = split_blocks(messages)
    if len(blocks) <= 2:
        return _shrink_in_place(messages, omitted_text=omitted_text)
    head, rest = blocks[0], blocks[1:]
    from .transforms import char_size

    if char_size(head) > HEAD_MAX_CHARS:
        head = clear_old_tool_results(head, keep_pairs=1)
    overhead = len(SUMMARY_TEMPLATE.format(omitted=0)) // 4 + 8
    tail_count = 1
    while tail_count < len(rest) and tail_count < TAIL_MAX_BLOCKS and is_exchange_block(rest[-tail_count - 1]):
        tail_count += 1
    tail = list(rest[-tail_count:])
    if sum(char_size(b) for b in tail) > TAIL_MAX_CHARS:
        flat = sum(tail, [])
        if len(flat) > 1:
            body = clamp_oversized(clear_old_tool_results(list(flat[:-1]), keep_pairs=1), 8000)
            tail = [[*body, flat[-1]]]
    middle = rest[:-tail_count]
    early: list[list[ModelMessage]] = []
    used = estimate_tokens(head) + sum(estimate_tokens(b) for b in tail) + overhead
    for block in reversed(middle):
        cost = estimate_tokens(block)
        if used + cost > limit:
            continue
        early.append(block)
        used += cost
    early.reverse()
    early_ids = {id(b) for b in early}
    omitted = [b for b in middle if id(b) not in early_ids]
    if not omitted:
        return _shrink_in_place(messages, omitted_text=omitted_text)
    body = omitted_text or SUMMARY_TEMPLATE.format(omitted=sum(len(b) for b in omitted))
    part = CompactionPart(content=body)
    tail_flat = sum(tail, [])
    new_part_msg = ModelRequest(parts=[part])
    last_old = _last_part_index(tail_flat)
    if last_old is None:
        return [*head, *sum(early, []), new_part_msg, *tail_flat], part
    return (
        [*head, *sum(early, []), *tail_flat[: last_old + 1], new_part_msg, *tail_flat[last_old + 1 :]],
        part,
    )


def _shrink_in_place(
    messages: list[ModelMessage], omitted_text: str | None = None
) -> tuple[list[ModelMessage], CompactionPart | None]:
    """无安全切口时确定性收缩；末条原样保留。"""
    if not messages:
        return list(messages), None
    before = estimate_tokens(messages)
    body_rest = list(messages[:-1])
    last = messages[-1]
    shrunk = clamp_oversized(clear_old_tool_results(body_rest, keep_pairs=1), 8000)
    after = estimate_tokens([*shrunk, last])
    if after >= before:
        return list(messages), None
    body = omitted_text or SUMMARY_TEMPLATE.format(omitted=max(1, len(body_rest)))
    part = CompactionPart(content=body)
    return [ModelRequest(parts=[part]), *shrunk, last], part


def _last_part_index(tail: list[ModelMessage]) -> int | None:
    for i in range(len(tail) - 1, -1, -1):
        if any(isinstance(p, CompactionPart) for p in tail[i].parts):
            return i
    return None


def make_compaction_result(
    request: Any,
    limit: int,
    omitted_text: str | None = None,
    given: list[ModelMessage] | None = None,
) -> CompactionResult | None:
    """包装 compact_messages 产物；kept_from = 相对 `given`（原历史）的后缀起点。

    `given` 用于框架校验：result.messages[kept_from:] 必须是给定原历史的末尾
    （允许 is 或 == 相等；尾部被清理/钳制重建的旧消息不计入 unchanged 后缀）。
    """
    src = request if isinstance(request, list) else request.messages
    messages, part = compact_messages(src, limit, omitted_text=omitted_text)
    if part is None:
        return None
    ref = given if given is not None else src
    kept_from = len(messages)
    for k in range(1, min(len(messages), len(ref)) + 1):
        same = messages[-k] is ref[-k] or messages[-k] == ref[-k]
        if same:
            kept_from = len(messages) - k
        else:
            break
    holder = next(i for i, m in enumerate(messages) if any(p is part for p in m.parts))
    if kept_from <= holder:
        kept_from = len(messages)
    return CompactionResult(
        messages=messages,
        part=part,
        handler="vxbot.compact",
        usage=RequestUsage(),
        kept_from=kept_from,
    )


async def summarize_omitted(agent: Any, omitted: list[ModelMessage]) -> str | None:
    """主模型抽事实摘要；失败返回 None（回退模板）。

    agent 可以是带 `.model` 的主 Agent（此时新建一个无工具/无能力的干净摘要 Agent，
    避免复用主 Agent 的 VxHarness 依赖 deps 而在嵌套调用里崩掉），
    也可以是只实现 async run(prompt) 的轻量替身。
    """
    if agent is None or not omitted:
        return None
    parts: list[str] = []
    for msg in omitted[:200]:
        for part in getattr(msg, "parts", []):
            content = getattr(part, "content", None)
            if isinstance(content, str):
                parts.append(content[:1000])
    if not parts:
        return None
    payload = "\n---\n" + "\n".join(parts)[:20000]
    try:
        model = getattr(agent, "model", None)
        if model is not None:  # pragma: no cover - 真实 LLM 摘要调用，由 FakeAgent 分支单测覆盖
            from pydantic_ai import Agent

            summarizer = Agent(model, instructions=SUMMARY_INSTRUCTIONS)
            result = await summarizer.run(payload)
        else:
            result = await agent.run(SUMMARY_INSTRUCTIONS + payload)
        text = str(result.output).strip()
        return text or None
    except Exception as exc:
        logger.warning("事实摘要失败，回退固定模板：%s: %s", type(exc).__name__, exc)
        return None


__all__ = [
    "SUMMARY_TEMPLATE",
    "SUMMARY_INSTRUCTIONS",
    "compact_messages",
    "make_compaction_result",
    "summarize_omitted",
    "prepare_for_compact",
]
