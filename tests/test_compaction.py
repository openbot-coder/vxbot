"""v0.5.0 Phase 3 验收：compact_messages 切口/配对语义与 compact_history 的 memory 注入。

对应 docs/v0.5.0-upgrade-plan.md §3.3 的 prune 测试映射（v0.4 dict 消息 → ModelMessage）。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import (
    CompactionPart,
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.test import TestModel

from vxbot.agent.compaction import compact_messages, make_compaction_result
from vxbot.agent.pai import AgentDeps, build_agent
from vxbot.agent.session import memory_path


def req(*parts) -> ModelMessage:
    return ModelRequest(parts=list(parts))


def resp(*parts) -> ModelMessage:
    return ModelResponse(parts=list(parts))


def user(text: str) -> UserPromptPart:
    return UserPromptPart(content=text)


def text(t: str) -> TextPart:
    return TextPart(content=t)


def call(cid: str, cmd: str = "echo hi") -> ToolCallPart:
    return ToolCallPart(tool_name="bash", args={"command": cmd, "description": "d"}, tool_call_id=cid)


def ret(cid: str, out: str = "ok") -> ToolReturnPart:
    return ToolReturnPart(tool_name="bash", content=out, tool_call_id=cid)


def assert_pairs_intact(messages, label):
    calls, returns = set(), set()
    for message in messages:
        for part in getattr(message, "parts", []):
            if isinstance(part, ToolCallPart):
                calls.add(part.tool_call_id)
            elif isinstance(part, ToolReturnPart):
                returns.add(part.tool_call_id)
    assert calls == returns, f"{label}: 工具配对被拆散 {calls ^ returns}"


def summary_parts(messages) -> list[CompactionPart]:
    return [p for m in messages for p in getattr(m, "parts", []) if isinstance(p, CompactionPart)]


def test_compact_skips_small_or_fitting():
    messages = [req(user("hi")), resp(text("ok"))]
    out, part = compact_messages(messages, limit=10_000)
    assert part is None and out == messages
    assert make_compaction_result(SimpleNamespace(messages=messages), 10_000) is None


def test_compact_noops_when_no_cut_available():
    # 两块以下无从切：原样返回
    messages = [req(user("a" * 100)), req(user("b" * 100))]
    out, part = compact_messages(messages, limit=50)
    assert part is None and out == messages

    # 全部属尾部恒保留（连续纯工具交换），没有可省略的
    messages = [req(user("u")), resp(call("a")), req(ret("a")), resp(call("b")), req(ret("b"))]
    out, part = compact_messages(messages, limit=1)
    assert part is None and out == messages


def test_compact_keeps_tool_pairs():
    messages = [req(user("T"))]
    messages += [req(user(f"filler{i}" + "y" * 100)) for i in range(20)]
    messages += [
        resp(text("x" * 100), call("a"), call("b"), call("c")),
        req(ret("a", "A" * 100), ret("b", "B" * 100), ret("c", "C" * 100)),
        req(user("[harness] turn 1")),
    ]

    out, part = compact_messages(messages, limit=600)

    assert part is not None
    assert len(summary_parts(out)) == 1
    assert_pairs_intact(out, "kept")
    assert any(any(isinstance(p, ToolCallPart) and p.tool_call_id == "a" for p in m.parts) for m in out), (
        "最近的工具交换必须保留"
    )


def test_compact_keeps_partial_middle_within_budget():
    messages = [
        req(user("T")),
        req(user("big1" + "y" * 400)),
        req(user("big2" + "y" * 400)),
        req(user("recent")),
        req(user("tail")),
    ]

    out, part = compact_messages(messages, limit=600)  # 放得下 big2 + 最近尾部，放不下 big1

    assert part is not None
    rendered = str(out)
    assert "big2" in rendered and "recent" in rendered and "tail" in rendered
    assert "big1" not in rendered


def test_compact_never_splits_tool_pairs():
    for limit in (30, 50, 150, 200):
        messages = [req(user("SYS"))]
        for i in range(30):
            messages.append(req(user(f"u{i}")))
            messages.append(resp(text(f"让我处理第 {i} 个任务。"), call(f"call_{i}")))
            messages.append(req(ret(f"call_{i}", f"r{i}")))

        out, _ = compact_messages(messages, limit)

        assert_pairs_intact(out, f"limit={limit}")


def test_compact_head_boundary_keeps_pairs_legal():
    messages = [req(user("SYS")), resp(text("先读文件"), call("call_0")), req(ret("call_0", "r0"))]
    for i in range(1, 30):
        messages.append(req(user(f"u{i}")))
        messages.append(resp(text(f"处理 {i}。"), call(f"call_{i}")))
        messages.append(req(ret(f"call_{i}", f"r{i}")))

    out, _ = compact_messages(messages, 60)

    # 头部 exchange（call_0/r0）随头部块整对保留或整对省略
    assert_pairs_intact(out, "head")


def test_compact_history_hook_injects_memory(tmp_path):
    """agent.compact_history 走 VxHarness 钩子：裁剪结果带摘要，memory 注入在摘要之后。"""
    cfg = SimpleNamespace(output_limit=100, agent_shell="bash", max_steps=5)
    mem = memory_path(tmp_path, "长任务")
    mem.parent.mkdir(parents=True, exist_ok=True)
    mem.write_text("关键事实：目标端口 8080", encoding="utf-8")
    agent = build_agent(cfg, model=TestModel(), mem_path=mem)
    deps = AgentDeps(cfg=cfg, mem_path=mem)
    # 真实 run 形态：请求/响应交替（纯相邻请求会被框架合并成单条，无法切块）
    history: list[ModelMessage] = [req(user("T")), resp(text("ok"))]
    for i in range(8):
        history.append(req(user(f"big{i}" + "y" * 1000)))
        history.append(resp(text("继续")))

    result = asyncio.run(agent.compact_history(history, deps=deps))

    out = result.all_messages()
    assert summary_parts(out), "裁剪应产生 CompactionPart 摘要"
    rendered = str(out)
    assert "目标端口 8080" in rendered  # memory 内容注入回来
    assert "[memory]" in rendered
    summary_index = next(i for i, m in enumerate(out) if summary_parts([m]))
    mem_index = next(i for i, m in enumerate(out) if "[memory]" in str(m))
    assert mem_index > summary_index, "compaction 在前、memory 在后"
