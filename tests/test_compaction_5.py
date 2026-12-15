"""#5 分级压缩验收：break 修正、事实摘要、预处理器。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import (
    CompactionPart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from vxbot.agent import compaction as c


def req(*parts):
    return ModelRequest(parts=list(parts))


def resp(*parts):
    return ModelResponse(parts=list(parts))


def test_break_fix_keeps_earlier_small_block():
    """中间大块放不下时，更早的小块仍应被保留（原 break 会一并丢弃）。"""
    messages = [
        req(UserPromptPart(content="T")),
        req(UserPromptPart(content="small" + "x" * 20)),
        req(UserPromptPart(content="huge" + "y" * 1000)),
        req(UserPromptPart(content="anotherhuge" + "y" * 1000)),
        req(UserPromptPart(content="tiny")),
        req(UserPromptPart(content="tail")),
    ]
    out, part = c.compact_messages(messages, 400)
    assert part is not None
    content = "".join(str(getattr(p, "content", "")) for m in out for p in m.parts if isinstance(p, UserPromptPart))
    assert "small" in content  # 更早的小块被保留
    assert "huge" not in content


def test_deduplicate_file_reads():
    messages = [
        resp(ToolCallPart(tool_name="read_file", args={"path": "a.py"}, tool_call_id="c1")),
        req(ToolReturnPart(tool_name="read_file", content="content A", tool_call_id="c1")),
        resp(ToolCallPart(tool_name="read_file", args={"path": "a.py"}, tool_call_id="c2")),
        req(ToolReturnPart(tool_name="read_file", content="content A", tool_call_id="c2")),
    ]
    out = c.deduplicate_file_reads(messages)
    returns = [p.content for m in out for p in m.parts if isinstance(p, ToolReturnPart)]
    assert any("已去重" in str(x) for x in returns)


def test_clear_old_tool_results():
    messages = [
        resp(ToolCallPart(tool_name="bash", args={}, tool_call_id="c0")),
        req(ToolReturnPart(tool_name="bash", content="old", tool_call_id="c0")),
        resp(ToolCallPart(tool_name="bash", args={}, tool_call_id="c1")),
        req(ToolReturnPart(tool_name="bash", content="new", tool_call_id="c1")),
    ]
    out = c.clear_old_tool_results(messages, keep_pairs=1)
    contents = [p.content for m in out for p in m.parts if isinstance(p, ToolReturnPart)]
    assert "old" not in contents and "new" in contents


def test_clamp_oversized():
    messages = [req(UserPromptPart(content="A" * 100)), req(UserPromptPart(content="short"))]
    out = c.clamp_oversized(messages, 20)
    content = out[0].parts[0].content
    assert "钳制" in content and len(content) < 100
    assert out[1].parts[0].content == "short"


def test_summarize_omitted_with_model():
    class FakeResult:
        output = "目标：测试\n已完成：无\n"

    class FakeAgent:
        async def run(self, prompt):
            assert "目标：" in prompt
            return FakeResult()

    out = asyncio.run(c.summarize_omitted(FakeAgent(), [req(UserPromptPart(content="历史片段"))]))
    assert "目标：测试" in out


def test_summarize_omitted_fallbacks():
    assert asyncio.run(c.summarize_omitted(None, [req(UserPromptPart(content="x"))])) is None
    assert asyncio.run(c.summarize_omitted(object(), [])) is None
    assert asyncio.run(c.summarize_omitted(object(), [req(TextPart(content="x"))])) is None

    class BadAgent:
        async def run(self, prompt):
            raise RuntimeError("fail")

    assert asyncio.run(c.summarize_omitted(BadAgent(), [req(UserPromptPart(content="x"))])) is None


def test_make_compaction_result_with_omitted_text():
    messages = [
        req(UserPromptPart(content="T")),
        req(UserPromptPart(content="a" * 500)),
        req(UserPromptPart(content="b" * 500)),
        req(UserPromptPart(content="tail")),
    ]
    result = c.make_compaction_result(SimpleNamespace(messages=messages), 100, omitted_text="自定义摘要")
    assert result is not None and "自定义摘要" in str(result.messages)


def _check(result, given):
    """跑框架的压缩结果校验（issue #12 的报错点）。"""
    from pydantic_ai._agent_graph import _check_compaction_result

    _check_compaction_result(result, given)


class _Req:
    def __init__(self, messages):
        self.messages = messages


def _build_double_history():
    messages = [req(UserPromptPart(content="T")), resp(TextPart(content="start"))]
    for i in range(30):
        messages.append(req(UserPromptPart(content=f"task{i}" + "y" * 300)))
        messages.append(
            resp(TextPart(content=f"step {i}"), ToolCallPart(tool_name="bash", args={}, tool_call_id=f"c{i}"))
        )
        messages.append(req(ToolReturnPart(tool_name="bash", content="r" * 300, tool_call_id=f"c{i}")))
    messages.append(req(UserPromptPart(content="continue")))
    return messages


def test_double_compaction_passes_framework_check():
    """issue #12 回归：连续两次压缩必须通过框架 _check_compaction_result。

    0.5.1 的 bug：旧 CompactionPart 被保留在新 part 之后，身份比对失败抛 UserError。
    0.7.2 结构性规避：early 块（可含旧 part）在新 part 之前，tail 只收纯工具交换块。
    """
    history = _build_double_history()

    # 第一次压缩
    r1 = c.make_compaction_result(_Req(history), 2500)
    assert r1 is not None, "第一次压缩应触发"
    _check(r1, history)
    h1 = list(r1.messages)

    # 模拟压缩后继续交互
    for i in range(10):
        h1.append(req(UserPromptPart(content=f"after{i}" + "z" * 300)))
        h1.append(resp(TextPart(content=f"go {i}"), ToolCallPart(tool_name="bash", args={}, tool_call_id=f"n{i}")))
        h1.append(req(ToolReturnPart(tool_name="bash", content="q" * 300, tool_call_id=f"n{i}")))

    # 第二次压缩（0.5.1 在此抛 UserError）
    r2 = c.make_compaction_result(_Req(h1), 2500)
    assert r2 is not None, "第二次压缩应触发"
    _check(r2, h1)

    # 新 part 必须是消息序列中最后一个 CompactionPart（旧 part 不能在其后）
    parts = [p for m in r2.messages for p in getattr(m, "parts", []) if isinstance(p, CompactionPart)]
    assert parts, "压缩结果应含摘要 part"
    assert parts[-1] is r2.part, "新摘要必须是最后一个 CompactionPart"


def test_unclosed_call_old_part_in_tail_passes():
    """issue #12 真实触发机制回归（生产实测复现）：

    轮次截断丢弃工具 return 而保留 call（steer 把 call/return 分到不同轮）→
    open_ids 永不闭合 → 旧 part 所在块吞到历史末尾成为「最后块」→
    tail_count 从 1 起算使最后块无条件进 tail → 旧 part 落在新 part 之后 →
    框架身份比对失败。修复：新 part 放到 tail 中最后一个旧 part 之后。
    """
    old_part_msg = req(CompactionPart(content="[旧摘要]"))
    given = [
        req(UserPromptPart(content="original task" + "T" * 300)),  # head
        req(UserPromptPart(content="middle round" + "M" * 600)),  # middle（触发压缩）
        resp(TextPart(content="go"), ToolCallPart(tool_name="bash", args={}, tool_call_id="a")),  # call 永不闭合
        old_part_msg,  # 加入同一块（open 非空）
        req(UserPromptPart(content="current request")),  # 仍在同一块
    ]

    r = c.make_compaction_result(_Req(given), 500)
    assert r is not None, "应触发压缩"
    _check(r, given)

    # 新 part 必须是最后一个 CompactionPart（旧 part 在其之前）
    parts = [p for m in r.messages for p in getattr(m, "parts", []) if isinstance(p, CompactionPart)]
    assert parts[-1] is r.part, "新摘要必须是最后一个 CompactionPart"
    # 旧 part 保留在新 part 之前（未被丢弃，只是位置调整）
    old_part_obj = old_part_msg.parts[0]
    old_idx = next(i for i, m in enumerate(r.messages) if any(p is old_part_obj for p in m.parts))
    new_idx = next(i for i, m in enumerate(r.messages) if r.part in m.parts)
    assert old_idx < new_idx, "旧 part 必须在新 part 之前"
    # 当前请求仍在（尾部保留）
    assert any(
        isinstance(p, UserPromptPart) and "current request" in str(p.content) for m in r.messages for p in m.parts
    ), "当前请求必须保留"
