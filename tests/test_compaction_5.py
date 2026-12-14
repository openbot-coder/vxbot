"""#5 分级压缩验收：break 修正、事实摘要、预处理器。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import (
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
