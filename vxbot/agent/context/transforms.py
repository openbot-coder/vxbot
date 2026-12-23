"""L2 确定性变形：只在压缩边界跑，不逐步重写历史（保 prompt cache）。"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

HEAD_MAX_CHARS = 40_000
CLAMP_MAX_CHARS = 8_000
INDEX_MARKER = "[memory-index]"


def is_index_injection(msg: ModelMessage) -> bool:
    """是否为每轮注入的 memory/index.md 长期记忆索引消息。"""
    from pydantic_ai.messages import ModelRequest

    return isinstance(msg, ModelRequest) and any(
        isinstance(p, UserPromptPart) and str(p.content).startswith(INDEX_MARKER) for p in msg.parts
    )


def char_size(messages: list[ModelMessage]) -> int:
    """内容字符数（仅用于 HEAD/TAIL 超长判断，不当 token 预算）。"""
    return sum(
        len(str(getattr(part, "content", "") or "")) + len(str(getattr(part, "args", "") or ""))
        for m in messages
        for part in m.parts
    )


def starts_user_turn(msg: ModelMessage) -> bool:
    from pydantic_ai.messages import ModelRequest

    return isinstance(msg, ModelRequest) and any(isinstance(p, UserPromptPart) for p in msg.parts)


def has_tool_returns(msg: ModelMessage) -> bool:
    from pydantic_ai.messages import ModelRequest

    return isinstance(msg, ModelRequest) and any(isinstance(p, ToolReturnPart) for p in msg.parts)


def rebuild(msg: ModelMessage, parts: list[Any]) -> ModelMessage:
    """替换 parts 但保留 usage/timestamp（禁用 msg.__class__(parts=...) 丢锚点）。"""
    try:
        return dataclasses.replace(msg, parts=parts)
    except TypeError:
        return msg.__class__(parts=parts)


def deduplicate_file_reads(messages: list[ModelMessage]) -> list[ModelMessage]:
    """同一路径 read_file 结果只保留最近一次，更早替换为占位符。"""
    path_of_call: dict[str, str] = {}
    last_call: dict[str, str] = {}
    for msg in messages:
        for part in getattr(msg, "parts", []):
            if isinstance(part, ToolCallPart) and part.tool_name == "read_file":
                args = part.args
                if isinstance(args, str):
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
        out.append(rebuild(msg, parts) if changed else msg)
    return out


def clear_old_tool_results(messages: list[ModelMessage], keep_pairs: int = 3) -> list[ModelMessage]:
    """只保留最近 keep_pairs 组工具结果正文，更早清空；调用/结果配对不动。"""
    return_indices = [i for i, m in enumerate(messages) if has_tool_returns(m)]
    cutoff = set(return_indices[-keep_pairs:]) if keep_pairs > 0 else set()
    out: list[ModelMessage] = []
    for i, msg in enumerate(messages):
        if i not in cutoff and has_tool_returns(msg):
            parts = [
                ToolReturnPart(tool_name=p.tool_name, content="[旧工具结果已清空]", tool_call_id=p.tool_call_id)
                if isinstance(p, ToolReturnPart)
                else p
                for p in msg.parts
            ]
            out.append(rebuild(msg, parts))
        else:
            out.append(msg)
    return out


def clamp_oversized(messages: list[ModelMessage], max_chars: int = CLAMP_MAX_CHARS) -> list[ModelMessage]:
    """钳制超长单条文本（保留头尾）；工具参数不动；未改动保持原对象。"""
    out: list[ModelMessage] = []
    for msg in messages:
        parts = []
        changed = False
        for part in getattr(msg, "parts", []):
            content = getattr(part, "content", None)
            if isinstance(content, str) and len(content) > max_chars:
                half = max_chars // 2
                clamped = content[:half] + f"…[钳制 {len(content) - max_chars} 字符]…" + content[-half:]
                if isinstance(part, ToolReturnPart):
                    parts.append(
                        ToolReturnPart(tool_name=part.tool_name, content=clamped, tool_call_id=part.tool_call_id)
                    )
                elif isinstance(part, ToolCallPart):  # pragma: no cover - ToolCallPart 无 content，不可达防御
                    parts.append(ToolCallPart(tool_name=part.tool_name, args=part.args, tool_call_id=part.tool_call_id))
                else:
                    parts.append(part.__class__(content=clamped))
                changed = True
            else:
                parts.append(part)
        out.append(rebuild(msg, parts) if changed else msg)
    return out


def prepare_for_compact(messages: list[ModelMessage]) -> list[ModelMessage]:
    """压缩前一次性跑完三档变形（仅压缩边界调用）。"""
    msgs = deduplicate_file_reads(messages)
    msgs = clear_old_tool_results(msgs, keep_pairs=1)
    return clamp_oversized(msgs, CLAMP_MAX_CHARS)
