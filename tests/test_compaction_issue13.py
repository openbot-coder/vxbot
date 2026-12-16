"""issue #13 验收：压缩治理（自检、强制降级、摘要开关、头尾预算、统计下落盘）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel

from vxbot.agent.context import compact as compaction
from vxbot.agent.context import stats as compaction_stats
from vxbot.agent.pai import AgentDeps, build_agent


def req(*parts):
    return ModelRequest(parts=list(parts))


def resp(*parts):
    return ModelResponse(parts=list(parts))


def user(t):
    return UserPromptPart(content=t)


def make_cfg(tmp_path, **kw):
    base = dict(output_limit=100, agent_shell="bash", max_steps=5, state_dir=tmp_path, context_window=2000)
    base.update(kw)
    return SimpleNamespace(**base)


def _big_history():
    history = [req(user("T"))]
    for i in range(8):
        history.append(req(user(f"big{i}" + "y" * 500)))
        history.append(resp(TextPart(content="继续")))
    return history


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


def test_compact_messages_head_over_budget_branch():
    """head 块超 HEAD_MAX_CHARS → 清旧工具结果分支（issue #13 P1-5）。"""
    msgs = [
        req(user("T" + "y" * 50_000)),
        resp(TextPart(content="ok")),
        req(user("b")),
        resp(TextPart(content="ok2")),
        req(user("c")),
    ]
    out, part = compaction.compact_messages(msgs, limit=40_000)
    assert part is not None
    assert "y" * 50_000 in str(out[0].parts[0].content)


def test_compact_history_selfcheck_skip_and_force_prune(tmp_path):
    """自检未通过 → 记 warning + 计数；连续达到阈值 → 确定性裁剪兜底。"""
    cfg = make_cfg(tmp_path, context_window=1000, compaction_force_prune_after=1)
    agent = build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)
    result = asyncio.run(agent.compact_history(_big_history(), deps=deps))
    assert result is not None
    assert deps.compaction_failures == 0
    stats = compaction_stats.read_stats(tmp_path)
    assert stats.get("selfcheck_skip", 0) >= 1
    assert stats.get("forced_prune", 0) >= 1


def test_compact_history_force_prune_no_cut(tmp_path):
    """确定性裁剪也无可切 → 不发生压缩并清零失败计数。"""
    cfg = make_cfg(tmp_path, compaction_force_prune_after=1)
    agent = build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)
    result = asyncio.run(agent.compact_history([req(user("a")), req(user("b"))], deps=deps))
    assert result.compactions == []
    assert len(result.all_messages()) == 2
    assert deps.compaction_failures == 0
    stats = compaction_stats.read_stats(tmp_path)
    assert stats.get("forced_prune", 0) >= 1


def _huge_history():
    history = [req(user("T"))]
    for i in range(20):
        history.append(req(user(f"big{i}" + "y" * 1000)))
        history.append(resp(TextPart(content="继续")))
    return history


def test_compact_history_summary_enabled(tmp_path, monkeypatch):
    """摘要显式开启且 omitted 足够 → 用模型摘要文本替代模板；返回 None 时回落模板。"""
    cfg = make_cfg(tmp_path, compaction_summary=True)
    agent = build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)

    async def fake_summary(agent_, omitted):
        return "事实摘要测试"

    monkeypatch.setattr(compaction, "summarize_omitted", fake_summary)
    result = asyncio.run(agent.compact_history(_huge_history(), deps=deps))
    assert "事实摘要测试" in str(result.all_messages())

    async def fake_none(agent_, omitted):
        return None

    monkeypatch.setattr(compaction, "summarize_omitted", fake_none)
    result = asyncio.run(agent.compact_history(_huge_history(), deps=deps))
    assert "固定栏目" in str(result.all_messages())


def test_compaction_p2_regression_20_rounds(tmp_path):
    """P2-6 回归：20+ 轮、每轮千字级历史 → 压缩后 token 显著低于阈值，且不会立刻再次触发。"""
    from pydantic_ai.messages import CompactionPart

    cfg = make_cfg(tmp_path, context_window=8000)
    agent = build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)
    history = _huge_history()
    threshold = int(8000 * 0.85)

    result = asyncio.run(agent.compact_history(history, deps=deps))
    msgs = result.all_messages()
    assert result.compactions, "应产生压缩记录"

    # (a) 压缩后估算 token 显著低于阈值
    after = compaction.estimate_tokens(msgs)
    assert after < threshold // 2, f"after={after} 应显著低于 threshold={threshold}"

    # (d) 输出中 CompactionPart 是最新一个 part（框架已校验 by identity，这里显式断言存在）
    parts = [p for m in msgs for p in getattr(m, "parts", []) if isinstance(p, CompactionPart)]
    assert parts, "应包含 CompactionPart"
    assert any("上下文已裁剪" in str(p.content) for p in parts)

    # (b) 压缩后的历史再压一次不应再触发（相邻任务不连续压缩）
    result2 = asyncio.run(agent.compact_history(msgs, deps=deps))
    assert result2.compactions == []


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
