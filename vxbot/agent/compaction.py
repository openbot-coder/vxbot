"""v0.5.0 上下文裁剪 + 事实摘要（v0.6.x #5）。

- 切口只落 user turn 边界，且不拆 assistant 工具调用与其结果（配对主动保证）；
- 中间被省略的历史以一条 CompactionPart 摘要替代；#5 起摘要用主模型抽真实事实，
  失败时回退固定栏目模板；
- 三档预处理器（去重文件读取 / 清空旧工具结果 / 钳制超长消息）由 pai 侧挂接。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from pydantic_ai.capabilities import CompactionRequest, CompactionResult
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage

logger = logging.getLogger(__name__)

HEAD_MAX_CHARS = 40_000  # 约 1 万 token：头部块超过则先清旧工具结果
TAIL_MAX_BLOCKS = 2  # 尾部只留最后一块 + 紧邻 1 个纯工具交换块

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


def estimate_tokens(messages: list[ModelMessage]) -> int:
    """按框架同源的约 4 字符/token 粗估历史 token 数（自检用）。"""
    return max(1, _size(messages) // 4)


def compact_messages(
    messages: list[ModelMessage], limit: int, omitted_text: str | None = None
) -> tuple[list[ModelMessage], CompactionPart | None]:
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
    if _size(head) > HEAD_MAX_CHARS:
        head = clear_old_tool_results(head, keep_pairs=1)
    overhead = len(SUMMARY_TEMPLATE.format(omitted=0)) + 32
    # 尾部恒保留：最后一块（含正在回答的请求）+ 至多 1 个紧邻纯工具交换块（P1-5 加预算）
    tail_count = 1
    while tail_count < len(rest) and tail_count < TAIL_MAX_BLOCKS and _is_exchange_block(rest[-tail_count - 1]):
        tail_count += 1
    tail = rest[-tail_count:]
    middle = rest[:-tail_count]
    # 摘要之后的尾部必须保持 given 中连续（框架 kept_from 校验）：只放 tail。
    # 中间块能放下的放在摘要之前（修原 break 过早停止：跳过放不下的大块后继续收小块）。
    early: list[list[ModelMessage]] = []
    used = _size(head) + sum(_size(b) for b in tail) + overhead
    for block in reversed(middle):
        cost = _size(block)
        if used + cost > limit:
            continue
        early.append(block)
        used += cost
    early.reverse()
    omitted = [b for b in middle if b not in early]
    if not omitted:
        return list(messages), None
    body = omitted_text or SUMMARY_TEMPLATE.format(omitted=sum(len(b) for b in omitted))
    part = CompactionPart(content=body)
    tail_flat = sum(tail, [])
    new_part_msg = ModelRequest(parts=[part])
    # issue #12：tail 中可能含旧 CompactionPart（轮次截断丢 return 使未闭合 call 的块
    # 吞到末尾成为最后块，被无条件收进 tail）。此时新 part 必须放在最后一个旧 part
    # 之后，否则旧 part 成为「最新 CompactionPart」，框架身份比对失败。
    last_old = _last_part_index(tail_flat)
    if last_old is None:
        return [*head, *sum(early, []), new_part_msg, *tail_flat], part
    return (
        [*head, *sum(early, []), *tail_flat[: last_old + 1], new_part_msg, *tail_flat[last_old + 1 :]],
        part,
    )


def _last_part_index(tail: list[ModelMessage]) -> int | None:
    """tail 中最后一个含 CompactionPart 的消息下标；没有则 None。"""
    for i in range(len(tail) - 1, -1, -1):
        if any(isinstance(p, CompactionPart) for p in tail[i].parts):
            return i
    return None


def make_compaction_result_shrunk(
    request: CompactionRequest | list[ModelMessage],
    limit: int,
    *,
    max_chars: int | None = None,
) -> CompactionResult | None:
    """确定性收缩路径（清旧工具结果+钳制）的 CompactionResult 组装。

    框架校验要求 kept_from 起的消息与给定历史的末尾逐条一致（同一对象）；
    clear_old_tool_results/clamp_oversized 会替换消息对象，直接用
    make_compaction_result 包装收缩产物会触发
    「the messages from there on must be ... unchanged」UserError（2026-12-17 事故）。
    因此：前缀按收缩后的消息裁剪，尾部还原为原始消息对象。
    """
    src = request.messages if not isinstance(request, list) else request
    shrunk = clamp_oversized(clear_old_tool_results(list(src), keep_pairs=1), max_chars or max(500, limit // 2))
    messages, part = compact_messages(shrunk, limit)
    if part is None:
        return None
    summary_index = next(i for i, m in enumerate(messages) if any(p is part for p in m.parts))
    kept_from = summary_index + 1
    tail_len = len(messages) - kept_from
    final = messages if tail_len == 0 else [*messages[:kept_from], *src[-tail_len:]]
    return CompactionResult(
        messages=final,
        part=part,
        handler="vxbot.compact",
        usage=RequestUsage(),
        kept_from=kept_from,
    )


def make_compaction_result(
    request: CompactionRequest,
    limit: int,
    omitted_text: str | None = None,
) -> CompactionResult | None:
    """把 compact_messages 的产物包装成 CompactionResult。"""
    src = request if isinstance(request, list) else request.messages
    messages, part = compact_messages(src, limit, omitted_text=omitted_text)
    if part is None:
        return None
    summary_index = next(i for i, m in enumerate(messages) if any(p is part for p in m.parts))
    return CompactionResult(
        messages=messages,
        part=part,
        handler="vxbot.compact",
        usage=RequestUsage(),
        kept_from=summary_index + 1,
    )


# ── v0.6.x #5：预处理器（确定性、零 LLM） ───────────────────────────────────


def deduplicate_file_reads(messages: list[ModelMessage]) -> list[ModelMessage]:
    """同一路径的 read_file 结果只保留最近一次，更早的替换为占位符。"""
    path_of_call: dict[str, str] = {}
    last_call: dict[str, str] = {}
    for msg in messages:
        for part in getattr(msg, "parts", []):
            if isinstance(part, ToolCallPart) and part.tool_name == "read_file":
                args = part.args
                if isinstance(args, str):  # pydantic_ai 的 ToolCallPart.args 可能是原始 JSON 字符串
                    try:
                        args = json.loads(args)
                    except (ValueError, TypeError):
                        args = {}
                if not isinstance(args, dict):
                    args = {}
                path = str(args.get("path", ""))
                path_of_call[part.tool_call_id] = path
                last_call[path] = part.tool_call_id
    out: list[ModelMessage] = []
    for msg in messages:
        parts = []
        changed = False
        for part in getattr(msg, "parts", []):
            if isinstance(part, ToolReturnPart) and part.tool_name == "read_file":
                path = path_of_call.get(part.tool_call_id, "")
                if last_call.get(path) != part.tool_call_id:
                    # 非最近一次读取：结果不重复携带内容，调用侧已知路径
                    parts.append(
                        ToolReturnPart(
                            tool_name=part.tool_name,
                            content="[已去重，见最近一次读取]",
                            tool_call_id=part.tool_call_id,
                        )
                    )
                    changed = True
                    continue
            parts.append(part)
        out.append(msg.__class__(parts=parts) if changed else msg)
    return out


def clear_old_tool_results(messages: list[ModelMessage], keep_pairs: int = 3) -> list[ModelMessage]:
    """只保留最近 keep_pairs 组工具结果的正文，更早的清空；调用/结果配对不动。"""
    return_indices = [i for i, m in enumerate(messages) if _has_tool_returns(m)]
    cutoff = set(return_indices[-keep_pairs:]) if keep_pairs > 0 else set()
    out: list[ModelMessage] = []
    for i, msg in enumerate(messages):
        if i not in cutoff and _has_tool_returns(msg):
            parts = [
                ToolReturnPart(tool_name=p.tool_name, content="[旧工具结果已清空]", tool_call_id=p.tool_call_id)
                if isinstance(p, ToolReturnPart)
                else p
                for p in msg.parts
            ]
            out.append(msg.__class__(parts=parts))
        else:
            out.append(msg)
    return out


def clamp_oversized(messages: list[ModelMessage], max_chars: int) -> list[ModelMessage]:
    """钳制超长单条消息的文本内容（保留头尾），工具参数不动；未改动消息保持原对象。"""
    out: list[ModelMessage] = []
    for msg in messages:
        parts = []
        changed = False
        for part in getattr(msg, "parts", []):
            content = getattr(part, "content", None)
            if isinstance(content, str) and len(content) > max_chars:
                half = max_chars // 2
                clamped = content[:half] + f"…[钳制 {len(content) - max_chars} 字符]…" + content[-half:]
                if isinstance(part, (ToolCallPart, ToolReturnPart)):
                    # 这两类 part 有必填的 tool_name/tool_call_id，不能只传 content 重建
                    if isinstance(part, ToolReturnPart):
                        parts.append(
                            ToolReturnPart(tool_name=part.tool_name, content=clamped, tool_call_id=part.tool_call_id)
                        )
                    else:
                        parts.append(
                            ToolCallPart(tool_name=part.tool_name, args=part.args, tool_call_id=part.tool_call_id)
                        )
                else:
                    parts.append(part.__class__(content=clamped))
                changed = True
            else:
                parts.append(part)
        out.append(msg.__class__(parts=parts) if changed else msg)
    return out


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


async def summarize_omitted(agent: Any, omitted: list[ModelMessage]) -> str | None:
    """用主模型从被省略的消息抽事实摘要；异常返回 None（调用方回退固定模板）。"""
    if agent is None or not omitted:
        return None
    parts: list[str] = []
    for msg in omitted[:200]:  # 控制输入规模
        for part in getattr(msg, "parts", []):
            content = getattr(part, "content", None)
            if isinstance(content, str):
                parts.append(content[:1000])
    if not parts:
        return None
    try:
        result = await agent.run(SUMMARY_INSTRUCTIONS + "\n---\n" + "\n".join(parts)[:20000])
        text = str(result.output).strip()
        return text or None
    except Exception as exc:  # 摘要失败必须可见（issue #13 P0-2）
        logger.warning("事实摘要失败，回退固定模板：%s: %s", type(exc).__name__, exc)
        return None


# ── mimocode-parity：provider-overflow 被动降级链 ───────────────────────────


def strip_media(messages: list[ModelMessage]) -> list[ModelMessage]:
    """去掉 BinaryContent 等二进制附件（mimocode stripMedia 对位）。"""
    import dataclasses as _dc

    out: list[ModelMessage] = []
    for m in messages:
        parts = getattr(m, "parts", None)
        if parts is None:
            out.append(m)
            continue
        changed = False
        new_parts = []
        for p in parts:
            c = getattr(p, "content", None)
            if isinstance(c, list) and c and any(isinstance(i, BinaryContent) for i in c):
                p = _dc.replace(p, content=[i for i in c if not isinstance(i, BinaryContent)])
                changed = True
            new_parts.append(p)
        out.append(_dc.replace(m, parts=new_parts) if changed else m)
    return out


def degrade_history(messages: list[ModelMessage], stage: int) -> list[ModelMessage]:
    """provider 400 prompt 超限时的降级重试历史（mimocode overflow 降级链对位）。

    stage 1：strip media + 清旧工具结果 + 钳制单条 4000 字符；
    stage 2：再保头 4 条 + 尾 40 条 + 钳制 2000 字符。
    """
    out = strip_media(list(messages))
    out = clear_old_tool_results(out, keep_pairs=1)
    out = clamp_oversized(out, 4000)
    if stage >= 2 and len(out) > 44:
        out = out[:4] + out[-40:]
        out = clamp_oversized(out, 2000)
    return out
