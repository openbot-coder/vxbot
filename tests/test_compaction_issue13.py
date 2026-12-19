"""issue #13 验收：压缩治理（自检、强制降级、摘要开关、头尾预算、统计下落盘）。"""

from __future__ import annotations

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)

from vxbot.agent.context import compact as compaction
from vxbot.agent.context import stats as compaction_stats


def req(*parts):
    return ModelRequest(parts=list(parts))


def resp(*parts):
    return ModelResponse(parts=list(parts))


def user(t):
    return UserPromptPart(content=t)


def test_compaction_stats_roundtrip(tmp_path):
    assert compaction_stats.read_stats(tmp_path) == {}
    compaction_stats.record_stat(tmp_path, "compacted")
    compaction_stats.record_stat(tmp_path, "compacted")
    assert compaction_stats.read_stats(tmp_path) == {"compacted": 2}
    # 损坏文件 → 返回空字典，不影响主流程
    (tmp_path / compaction_stats.STATS_NAME).write_text("not json", encoding="utf-8")
    assert compaction_stats.read_stats(tmp_path) == {}


def test_estimate_tokens_simple():
    assert compaction.estimate_tokens([req(user("x" * 400))]) >= 100


def test_split_blocks_orphan_tool_call_does_not_degenerate():
    """issue #13 追加回归：中断留下未答工具调用（孤儿）时，分块不能退化成 1~2 块。

    场景：工具调用被中断（无 ToolReturnPart），其后仍有多个用户轮次。
    修复前 open_ids 永不清空 → 整段历史粘成一块 → 压缩必然 no-op（omitted=0）。
    """
    from pydantic_ai.messages import ToolCallPart, ToolReturnPart

    history = [
        req(user("轮次1")),
        resp(ToolCallPart(tool_name="bash", args={"command": "ls"}, tool_call_id="orphan-1")),
        # 注意：没有对应的 ToolReturnPart —— 模拟工具执行被中断
        req(user("轮次2")),
        resp(TextPart(content="好的")),
        req(user("轮次3")),
        resp(TextPart(content="继续")),
        req(user("轮次4")),
    ]

    blocks = compaction.split_blocks(history)
    assert len(blocks) >= 3, f"孤儿调用后仍应按用户轮次切块，实际 {len(blocks)} 块"

    # 正常配对场景仍不能被拆散
    paired = [
        req(user("轮次1")),
        resp(ToolCallPart(tool_name="bash", args={"command": "ls"}, tool_call_id="c1")),
        req(ToolReturnPart(tool_name="bash", content="输出", tool_call_id="c1")),
        req(user("轮次2")),
        resp(TextPart(content="好的")),
    ]
    blocks2 = compaction.split_blocks(paired)
    for b in blocks2:
        calls = {p.tool_call_id for m in b for p in m.parts if isinstance(p, ToolCallPart)}
        rets = {p.tool_call_id for m in b for p in m.parts if isinstance(p, ToolReturnPart)}
        assert calls == rets, "配对的调用与返回必须落在同一块"
