"""会话持久化：原子写、last_good 兜底、允许模型自行编辑 transcript。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..util import log


def prune_messages(messages: list[dict[str, Any]], limit: int) -> None:
    """上下文超限时保留开头与最近若干轮，中间用一条摘要替代；切口不拆散 tool 配对。"""
    if len(messages) <= 4 or sum(len(str(m)) for m in messages) <= limit:
        return
    tail_start = len(messages) - 2
    while tail_start > 2 and messages[tail_start].get("role") == "tool":
        tail_start -= 1  # tail 不能以孤儿 tool 结果开头，否则 API 会 400
    head, tail = messages[:2], messages[tail_start:]
    kept: list[dict[str, Any]] = []
    for msg in reversed(messages[2:tail_start]):
        candidate = [msg] + kept
        if sum(len(str(m)) for m in head + candidate + tail) > limit:
            break
        kept = candidate
    omitted = tail_start - 2 - len(kept)
    if omitted > 0:
        summary = {"role": "user", "content": f"[已省略 {omitted} 条历史消息以控制上下文。]"}
        messages[:] = head + [summary] + kept + tail
    else:  # pragma: no cover - 恰好放下全部历史时的分支
        messages[:] = head + kept + tail
    enforce_tool_pairs(messages)


def repair_tool_pairs(messages: list[dict[str, Any]]) -> None:
    """模型编辑 transcript 后可能出现孤儿 tool_call，补 NO_RESULT 避免 API 400。"""
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    repaired: list[dict[str, Any]] = []
    for message in messages:
        repaired.append(message)
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                if call.get("id") not in answered:
                    repaired.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "content": "[harness] NO_RESULT：该工具调用没有结果（transcript 编辑后缺失）",
                        }
                    )
    messages[:] = repaired


def _drop_unanswered(out: list[dict[str, Any]], open_index: int, open_ids: set) -> None:
    """该 assistant 迟迟没有等来结果：剥掉未答的 tool_calls，剥空则整条丢弃。"""
    message = out[open_index]
    remaining = [c for c in message.get("tool_calls") or [] if c.get("id") not in open_ids]
    if remaining:
        message["tool_calls"] = remaining
        return
    message.pop("tool_calls", None)
    if not (message.get("content") or "").strip():
        out.pop(open_index)


def enforce_tool_pairs(messages: list[dict[str, Any]]) -> None:
    """归一化 tool 配对：丢孤儿 tool 结果、剥掉未答的 tool_calls。

    裁剪（prune_messages 的省略切口 / LLM 失败后的压缩切口）可能把 assistant.tool_calls
    与对应 tool 结果拆到切口两侧，直接发给 API 会 400。这里按“结果必须紧随其 assistant”
    重建合法性：孤儿结果丢弃；被隔开/被省略而无结果的调用从 assistant 上剥掉。
    """
    out: list[dict[str, Any]] = []
    open_index: int | None = None
    open_ids: set = set()
    for msg in messages:
        if msg.get("role") == "tool":
            call_id = msg.get("tool_call_id")
            if call_id in open_ids:
                open_ids.discard(call_id)
                out.append(msg)
                if not open_ids:
                    open_index = None
            continue  # 孤儿 tool 结果（assistant 已被切掉）直接丢弃
        if open_ids:
            _drop_unanswered(out, open_index, open_ids)
            open_ids = set()
            open_index = None
        out.append(msg)
        if msg.get("role") == "assistant" and msg.get("tool_calls"):
            open_index = len(out) - 1
            open_ids = {c.get("id") for c in msg["tool_calls"]}
    if open_ids:
        _drop_unanswered(out, open_index, open_ids)
    messages[:] = out


def valid_messages(value) -> bool:
    if not isinstance(value, list) or not value:  # pragma: no cover - 非法 transcript 防御
        return False
    for item in value:
        if not isinstance(item, dict) or item.get("role") not in (
            "system",
            "user",
            "assistant",
            "tool",
        ):  # pragma: no cover
            return False
        if item["role"] == "tool" and not isinstance(item.get("tool_call_id"), str):  # pragma: no cover
            return False
        content = item.get("content")
        if content is not None and not isinstance(content, (str, list)):  # pragma: no cover - 非法 content 类型
            return False
        if isinstance(content, list) and not all(isinstance(part, dict) for part in content):  # pragma: no cover
            return False
        if "tool_calls" in item and not isinstance(item["tool_calls"], list):  # pragma: no cover
            return False
    return True


class Transcript:
    """FreeHand 式会话文件：原子写、last_good 兜底、允许模型自行编辑。"""

    def __init__(self, state_dir: Path, task: str):
        key = hashlib.sha256(task.encode("utf-8")).hexdigest()[:12]
        self.path = state_dir / "transcripts" / f"{key}.json"
        self.good = self.path.with_suffix(".last_good.json")
        self._hash = ""

    def load(self, initial: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for path in (self.path, self.good):
            try:
                payload = path.read_text(encoding="utf-8")
                items = json.loads(payload).get("items")
                if valid_messages(items):
                    self._hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    return list(items)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return initial

    def save(self, messages: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"items": messages}, ensure_ascii=False, indent=2)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(self.path)
        self.good.write_text(payload, encoding="utf-8")
        self._hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def adopt_edit(self, messages: list[dict[str, Any]], tail: list[dict[str, Any]]) -> list[dict[str, Any]]:
        try:
            payload = self.path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - 文件不可读
            return messages
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if digest == self._hash:
            return messages
        self._hash = digest
        try:
            items = json.loads(payload).get("items")
        except (ValueError, TypeError, AttributeError):  # pragma: no cover - 非法 JSON 防御
            items = None
        if not valid_messages(items) or items[0].get("role") != "system":  # pragma: no cover - 格式非法防御
            log("[harness] transcript 编辑格式无效（首条必须是 system），已忽略")
            return messages
        repair_tool_pairs(items)
        log(f"[harness] 已采纳模型对 transcript 的编辑（保留本轮 {len(tail)} 条）")
        return list(items) + tail
