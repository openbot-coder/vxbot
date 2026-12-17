"""mimocode-parity：覆盖率补齐（降级链边界、逐轮落盘空分支、收缩重试、杂项分支）。"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic_ai.conversation import Conversation
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage

from vxbot.agent import compaction, core


def req(*parts):
    return ModelRequest(parts=list(parts))


def resp(*parts):
    return ModelResponse(parts=list(parts))


def make_cfg(tmp_path):
    return SimpleNamespace(
        state_dir=str(tmp_path),
        max_steps=5,
        context_window=128000,
        compaction_target_fraction=0.35,
        model=None,
    )


def test_clear_old_tool_results_read_file_args_variants():
    """read_file 工具调用配对：args 为 JSON 字符串 / dict / 非 dict 三种形态。"""
    history = [
        req(ToolCallPart(tool_name="read_file", args=json.dumps({"path": "/a.txt"}), tool_call_id="c1")),
        resp(ToolReturnPart(tool_name="read_file", content="x" * 500, tool_call_id="c1")),
        req(ToolCallPart(tool_name="read_file", args={"path": "/b.txt"}, tool_call_id="c2")),
        resp(ToolReturnPart(tool_name="read_file", content="y" * 500, tool_call_id="c2")),
        req(ToolCallPart(tool_name="read_file", args="not-json", tool_call_id="c3")),
        resp(ToolReturnPart(tool_name="read_file", content="z" * 500, tool_call_id="c3")),
    ]
    out = compaction.clear_old_tool_results(history, keep_pairs=1)
    assert len(out) <= len(history)


def test_clamp_oversized_tool_call_part(monkeypatch):
    """带 content 的 ToolCallPart 子类（兼容旧版本字段）走专用重建分支。"""

    class FakeToolCallPart:
        def __init__(self, tool_name, args, tool_call_id, content=None):
            self.tool_name = tool_name
            self.args = args
            self.tool_call_id = tool_call_id
            self.content = content

    part = FakeToolCallPart(tool_name="t", args={"k": "v"}, tool_call_id="c1", content="x" * 100)
    monkeypatch.setattr(compaction, "ToolCallPart", FakeToolCallPart)
    out = compaction.clamp_oversized([req(part)], 10)
    assert isinstance(out[0].parts[0], FakeToolCallPart)
    assert len(str(out[0].parts[0].content)) <= 30


def test_strip_media_non_part_message():
    out = compaction.strip_media([ModelRequest(parts=[]), "not-a-message"])
    assert out[1] == "not-a-message"


def test_degrade_history_stage2_truncates_long_history():
    msgs = [req(UserPromptPart(content=f"m{i}" + "y" * 3000)) for i in range(60)]
    out = compaction.degrade_history(msgs, 2)
    assert len(out) == 44


def test_compact_history_shrink_retry(tmp_path):

    # 收缩路径走 make_compaction_result_shrunk：框架契约——kept_from 起的消息
    # 必须与给定历史末尾逐条同一（不得替换尾对象，否则触发 UserError）
    history = [
        req(UserPromptPart(content="h" * 3000)),
        resp(TextPart(content="G" * 50_000)),
        req(UserPromptPart("继续")),
    ]
    result = compaction.make_compaction_result_shrunk(SimpleNamespace(messages=history), 2000)
    assert result is not None
    kept = result.messages[result.kept_from :]
    assert kept and all(m is orig_msg for m, orig_msg in zip(kept, history[-len(kept) :]))


class FakeStreamed:
    def __init__(self, conversation):
        self._conversation = conversation
        self.result = None

    async def stream_text(self, debounce_by=None):
        yield "降级后完成"

    async def drain(self):
        return None

    async def get_output(self):
        return "降级后完成"


def test_run_agent_fake_bare_generator_degrade_and_save(tmp_path):
    """裸 async generator 路径 + progress 回调抛异常被吞 + captured.conversation 为空的逐轮落盘分支。"""
    import vxbot.agent.core as core_mod

    state = {"n": 0}

    def make_conv():
        return Conversation(
            messages=[req(UserPromptPart(content="任务")), resp(TextPart(content="降级后完成"))],
            usage=RunUsage(),
        )

    class FakeNode:
        async def __aenter__(self):
            return self._streamed

        async def __aexit__(self, *exc):
            return False

        def stream(self, ctx):
            self._streamed = FakeStreamed(make_conv())
            return self

        async def stream_text(self, debounce_by=None):
            yield "降级后完成"

        async def drain(self):
            return None

        async def get_output(self):
            return "降级后完成"

    class FakeRun:
        ctx = None

        def __init__(self, conv):
            self._conv = conv

        def __aiter__(self):
            async def _gen():
                yield FakeNode()

            return _gen()

        @property
        def result(self):
            return SimpleNamespace(output="降级后完成", conversation=self._conv, usage=RunUsage())

    class FakeAgent:
        @staticmethod
        def is_model_request_node(node):
            return True

        def iter(self, *a, **kw):
            state["n"] += 1

            async def _gen():
                if state["n"] == 3:
                    # 任务二第一轮：降级链触发点（任务一 1 次 + 任务二第一次失败 1 次）
                    raise ModelHTTPError(
                        400, "fast", {"message": "Prompt exceeds max length", "type": "upstream_error", "code": "1261"}
                    )
                yield FakeRun(make_conv())

            return _gen()

    orig = core_mod.build_agent
    core_mod.build_agent = lambda *a, **kw: FakeAgent()

    def bad_progress(event):
        raise RuntimeError("progress sink down")

    try:
        out1 = asyncio.run(core.run_agent("任务一", make_cfg(tmp_path), on_progress=bad_progress))
        out2 = asyncio.run(core.run_agent("任务二", make_cfg(tmp_path), on_progress=bad_progress))
    finally:
        core_mod.build_agent = orig
    assert out1.startswith("降级后完成")
    assert out2.startswith("降级后完成")


def test_save_captured_with_prior_usage(tmp_path):
    """异常路径落盘时 prior_usage 累计回写（跨任务 usage 恢复分支）。"""
    import sqlite3 as _sqlite3

    calls = {"n": 0}

    def fn(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelResponse(parts=[TextPart(content="第一轮完成")])
        if calls["n"] == 2:
            # 空回复触发 nudge 重跑（顺带覆盖流式下空回复分支）
            return ModelResponse(parts=[])
        raise RuntimeError("boom")

    asyncio.run(core.run_agent("任务一", make_cfg(tmp_path), model=FunctionModel(function=fn)))
    out = asyncio.run(core.run_agent("任务二", make_cfg(tmp_path), model=FunctionModel(function=fn)))
    assert "LLM 调用失败" in out
    db = _sqlite3.connect(tmp_path / "sessions.db")
    blob = json.dumps(db.execute("SELECT record_json FROM conversations").fetchall(), default=str)
    db.close()
    assert blob != "[]"


def test_deduplicate_file_reads_args_variants():
    """同路径 read_file 去重：args 为 JSON 字符串 / dict / 非 dict。"""
    history = [
        req(ToolCallPart(tool_name="read_file", args=json.dumps({"path": "/a.txt"}), tool_call_id="c1")),
        resp(ToolReturnPart(tool_name="read_file", content="旧内容1", tool_call_id="c1")),
        req(ToolCallPart(tool_name="read_file", args={"path": "/a.txt"}, tool_call_id="c2")),
        resp(ToolReturnPart(tool_name="read_file", content="旧内容2", tool_call_id="c2")),
        req(ToolCallPart(tool_name="read_file", args="not-json", tool_call_id="c3")),
        resp(ToolReturnPart(tool_name="read_file", content="最新内容", tool_call_id="c3")),
        req(ToolCallPart(tool_name="read_file", args="[1, 2]", tool_call_id="c4")),
        resp(ToolReturnPart(tool_name="read_file", content="最新内容2", tool_call_id="c4")),
    ]
    out = compaction.deduplicate_file_reads(history)
    texts = [str(p.content) for m in out for p in m.parts if isinstance(p, ToolReturnPart)]
    assert "[已去重，见最近一次读取]" in texts[0]
    assert texts[-1] == "最新内容2"


def test_run_agent_empty_store_degrade_fail_fast(tmp_path):
    """空会话库 + 降级触发但无历史可降 → 快速失败分支（base_conv is None）。"""
    import vxbot.agent.core as core_mod

    class FakeAgent:
        @staticmethod
        def is_model_request_node(node):
            return True

        def iter(self, *a, **kw):
            async def _gen():
                raise ModelHTTPError(
                    400, "fast", {"message": "Prompt exceeds max length", "type": "upstream_error", "code": "1261"}
                )
                yield None  # pragma: no cover

            return _gen()

    orig = core_mod.build_agent
    core_mod.build_agent = lambda *a, **kw: FakeAgent()
    try:
        out = asyncio.run(core.run_agent("任务", make_cfg(tmp_path), model=None))
    finally:
        core_mod.build_agent = orig
    # 空会话库 + FakeAgent（captured.conversation 为空）→ 无历史可降级 → 快速失败
    assert "LLM 调用失败" in out
    assert "Prompt exceeds max length" in out


def _make_after_model_request(tmp_path):
    from pydantic_ai.models.test import TestModel

    from vxbot.agent.pai import AgentDeps, VxHarness, build_agent

    cfg = SimpleNamespace(output_limit=100, agent_shell="bash", max_steps=5, state_dir=tmp_path, context_window=2000)
    build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)
    harness = VxHarness()
    return harness.after_model_request, deps


def test_after_model_request_non_stream_raises_model_retry(tmp_path, monkeypatch):
    """stream_mode=False 时空回复/截断走 ModelRetry（防御分支）。"""
    from pydantic_ai import ModelRetry
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.usage import RequestUsage

    fn, deps = _make_after_model_request(tmp_path)
    ctx = SimpleNamespace(deps=deps)
    # 空回复
    response = ModelResponse(parts=[], usage=RequestUsage(input_tokens=1, output_tokens=1))
    with pytest.raises(ModelRetry):
        asyncio.run(fn(ctx=ctx, request_context=None, response=response))
    # 截断
    fn2, deps3 = _make_after_model_request(tmp_path)
    response2 = ModelResponse(
        parts=[TextPart(content="截断的输出")], usage=RequestUsage(input_tokens=1, output_tokens=1)
    )
    response2.finish_reason = "length"
    with pytest.raises(ModelRetry):
        asyncio.run(fn2(ctx=SimpleNamespace(deps=deps3), request_context=None, response=response2))


def test_save_captured_prior_usage_after_tool_round(tmp_path):
    """第二任务内先跑一轮工具、随后异常 → 失败落盘带上 prior_usage 累计（125 行）。"""
    from test_vxbot import make_cfg as full_cfg
    from test_vxbot import model_reply, tool_part

    calls = {"n": 0}

    def fn(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return model_reply("第一任务完成")
        if calls["n"] == 2:
            return model_reply(tool_calls=[tool_part("c1", "echo hello", "跑一下")], prompt=25000, output=5000)
        raise RuntimeError("boom-after-tool")

    cfg = full_cfg(tmp_path)
    asyncio.run(core.run_agent("任务一", cfg, model=FunctionModel(function=fn), scope="test-scope"))
    out = asyncio.run(core.run_agent("任务二", cfg, model=FunctionModel(function=fn), scope="test-scope"))
    assert "boom-after-tool" in out


def test_content_texts_unknown_part_with_str_content():
    """未知 part 类型且 content 为 str → 走 else 分支提取文本（session.py 117-119）。"""
    from vxbot.agent.memory.session import _content_texts

    class OddPart:
        content = "奇怪的 part 文本"

    text = _content_texts([OddPart()])
    assert "奇怪的 part 文本" in text


def test_atomic_write_permission_error_retry(tmp_path):
    """写入遇 PermissionError（Windows 并发锁）→ 重试成功（wiki.py 147-150）。"""
    import os as _os
    from unittest import mock

    from vxbot.agent.memory import wiki

    target = tmp_path / "p" / "page.md"
    real_replace = _os.replace
    state = {"n": 0}

    def flaky_replace(src, dst):
        state["n"] += 1
        if state["n"] == 1:
            raise PermissionError(13, "模拟 Windows 并发写")
        return real_replace(src, dst)

    with mock.patch.object(wiki.os, "replace", side_effect=flaky_replace):
        wiki.atomic_write(target, "正文内容")
    assert target.read_text(encoding="utf-8") == "正文内容"


def test_entry_text_tool_args_unserializable():
    """工具调用 args 不可 JSON 序列化 → 回退 str()（session.py 117-119）。"""
    from vxbot.agent.memory import session as session_mod

    part = ToolCallPart(tool_name="bash", args={"cmd": object()}, tool_call_id="c1")
    # 找到消费 ToolCallPart 的文本构建函数并直接断言不抛异常
    text = session_mod.extract_entry_text(resp(part))
    assert "bash" in text


def test_extract_entry_text_unknown_part_with_str_content():
    """extract_entry_text 的未知 part else 分支（session.py 117-119）。"""

    class OddPart:
        content = "未知 part 的文本"

    from vxbot.agent.memory import session as session_mod

    text = session_mod.extract_entry_text(req(OddPart()))
    assert "未知 part 的文本" in text


def test_run_agent_transport_error_retries_from_saved_history(tmp_path, monkeypatch):
    """传输层中断（ModelAPIError 非 HTTP/拒绝）：以已落盘历史为基底自动重试，任务继续。"""
    import sqlite3

    from pydantic_ai.exceptions import ModelAPIError
    from pydantic_ai.models.function import FunctionModel
    from test_vxbot import make_cfg, model_reply, tool_part

    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        await real_sleep(0)

    monkeypatch.setattr(core.asyncio, "sleep", fast_sleep)

    calls = []

    def flaky(messages, info):
        calls.append(len(messages))
        if len(calls) == 1:
            return model_reply(tool_calls=[tool_part("c1", "echo hi", "hi")])
        if len(calls) == 2:
            raise ModelAPIError(
                "fast",
                "transport error: error decoding response body: stream error received: "
                "unexpected internal error encountered",
            )
        return model_reply("重试后完成")

    out = asyncio.run(core.run_agent("传输中断任务", make_cfg(tmp_path), model=FunctionModel(function=flaky)))
    assert out.startswith("重试后完成")
    assert len(calls) == 3

    db = sqlite3.connect(tmp_path / "sessions.db")
    texts = " ".join(t for (t,) in db.execute("select entry_text from entries"))
    assert "传输中断任务" in texts and "重试后完成" in texts


def test_compact_history_shrink_branch_runs(tmp_path, monkeypatch):
    """收缩重试分支被执行：首次压缩返回 None 且估算超预算 → make_compaction_result_shrunk。"""
    import asyncio as _asyncio

    from pydantic_ai.messages import TextPart as _TP
    from pydantic_ai.messages import UserPromptPart as _UPP
    from pydantic_ai.models.test import TestModel
    from test_compaction_5 import req, resp

    from vxbot.agent.pai import AgentDeps, build_agent

    cfg = SimpleNamespace(output_limit=100, agent_shell="bash", max_steps=5, state_dir=tmp_path, context_window=2000)
    agent = build_agent(cfg, model=TestModel())
    deps = AgentDeps(cfg=cfg)
    history = [req(_UPP(content="h" * 3000)), resp(_TP(content="G" * 50_000))]

    orig_cm = compaction.compact_messages
    seen = []

    def cm(messages, limit_, omitted_text=None):
        # 首次返回 None，触发收缩重试分支；收缩后走真实压缩
        seen.append(len(seen))
        if len(seen) == 1:
            return list(messages), None
        return orig_cm(messages, limit_, omitted_text)

    monkeypatch.setattr(compaction, "compact_messages", cm)

    # make_compaction_result 内部会再调一次 compact_messages（裁剪成功），
    # 需让其首次也返回 None，才能进入收缩重试分支
    orig_mcr = compaction.make_compaction_result
    mcr_calls = []

    def mcr(src, limit_, omitted_text=None):
        mcr_calls.append(1)
        if len(mcr_calls) == 1:
            return None
        return orig_mcr(src, limit_, omitted_text)

    monkeypatch.setattr(compaction, "make_compaction_result", mcr)

    run_result = _asyncio.run(agent.compact_history(history, deps=deps))
    assert len(seen) >= 2  # 首次 None + 收缩路径内部压缩
    assert run_result is not None

    # 连续失败 → 确定性裁剪分支（forced prune 同走 make_compaction_result_shrunk）
    deps.compaction_failures = 2
    run_result2 = _asyncio.run(agent.compact_history(history, deps=deps))
    assert run_result2 is not None
