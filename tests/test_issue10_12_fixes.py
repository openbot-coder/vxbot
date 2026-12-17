"""issue #10/#12 修复验收：build_graph 降级、压缩断言文案区分、双压缩回归。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.exceptions import UserError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.core import _is_compaction_assertion, run_agent

COMPACTION_MSG = (
    "The history compacted by 'vxbot.compact' must contain its CompactionResult.part "
    "object itself, as its latest CompactionPart"
)


# -- _is_compaction_assertion ----------------------------------------------
def test_is_compaction_assertion_direct():
    assert _is_compaction_assertion(UserError(COMPACTION_MSG)) is True


def test_is_compaction_assertion_via_cause():
    try:
        try:
            raise UserError(COMPACTION_MSG)
        except UserError as inner:
            raise RuntimeError("wrap") from inner
    except RuntimeError as exc:
        assert _is_compaction_assertion(exc) is True


def test_is_compaction_assertion_negative():
    assert _is_compaction_assertion(UserError("some other error")) is False
    assert _is_compaction_assertion(ValueError("boom")) is False


# -- run_agent 压缩断言文案 --------------------------------------------------
def test_run_agent_compaction_assertion_message(tmp_path):
    """压缩算法断言失败时，返回「本地断言」文案而非「LLM 调用失败」。"""
    cfg = SimpleNamespace(
        api_key="sk-t",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=3,
        bash_timeout=10,
        output_limit=8000,
        workdir=str(tmp_path),
        state_dir=tmp_path,
        agent_shell="auto",
        compaction_fraction=0.85,
        context_window=128000,
        max_import_rounds=100,
        min_keep_rounds=50,
        web_proxy="",
        web_timeout=30,
        web_search_engine="bing",
        web_max_bytes=1024,
        web_max_chars=1000,
        web_allow_local=False,
        subagent_max_steps=20,
        wiki_stale_days=90,
        wiki_min_trust="unverified",
    )

    class FakeAgent:
        @staticmethod
        def is_model_request_node(node):
            return True

        def iter(self, *a, **kw):
            async def _gen():
                raise UserError(COMPACTION_MSG)
                yield None  # pragma: no cover

            return _gen()

    import vxbot.agent.core as core_mod

    orig = core_mod.build_agent
    core_mod.build_agent = lambda *a, **kw: FakeAgent()
    try:
        out = asyncio.run(run_agent("任务", cfg))
    finally:
        core_mod.build_agent = orig

    assert "上下文压缩算法错误" in out
    assert "非模型/网关问题" in out
    assert "LLM 调用失败" not in out


def test_run_agent_gateway_error_message(tmp_path):
    """普通模型错误仍返回「LLM 调用失败」文案。"""
    cfg = SimpleNamespace(
        api_key="sk-t",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=3,
        bash_timeout=10,
        output_limit=8000,
        workdir=str(tmp_path),
        state_dir=tmp_path,
        agent_shell="auto",
        compaction_fraction=0.85,
        context_window=128000,
        max_import_rounds=100,
        min_keep_rounds=50,
        web_proxy="",
        web_timeout=30,
        web_search_engine="bing",
        web_max_bytes=1024,
        web_max_chars=1000,
        web_allow_local=False,
        subagent_max_steps=20,
        wiki_stale_days=90,
        wiki_min_trust="unverified",
    )

    class FakeAgent:
        @staticmethod
        def is_model_request_node(node):
            return True

        def iter(self, *a, **kw):
            async def _gen():
                raise RuntimeError("connection reset")
                yield None  # pragma: no cover

            return _gen()

    import vxbot.agent.core as core_mod

    orig = core_mod.build_agent
    core_mod.build_agent = lambda *a, **kw: FakeAgent()
    try:
        out = asyncio.run(run_agent("任务", cfg))
    finally:
        core_mod.build_agent = orig

    assert "LLM 调用失败" in out
    assert "上下文压缩算法错误" not in out


# -- remember build_graph 降级（issue #10） --------------------------------
def test_remember_build_graph_failure_degrades(tmp_path, monkeypatch):
    """write_page 成功但 build_graph 抛 OSError 时，不中断主调用，返回降级提示。"""
    from vxbot.agent import pai as pai_mod
    from vxbot.agent.memory import wiki as wiki_mod

    def fake_build_graph(bundle):
        raise OSError("disk full")

    monkeypatch.setattr(wiki_mod, "build_graph", fake_build_graph)

    cfg = SimpleNamespace(
        api_key="sk-t",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=5,
        bash_timeout=60,
        output_limit=8000,
        workdir=str(tmp_path),
        state_dir=tmp_path,
        agent_shell="auto",
        wiki_stale_days=90,
        wiki_min_trust="unverified",
        compaction_fraction=0.85,
        context_window=128000,
        max_import_rounds=100,
        min_keep_rounds=50,
        web_proxy="",
        web_timeout=30,
        web_search_engine="bing",
        web_max_bytes=1024,
        web_max_chars=1000,
        web_allow_local=False,
        subagent_max_steps=20,
    )

    calls = {"n": 0}

    def scripted(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="remember",
                        args={"title": "降级测试", "content": "正文内容", "t": "lesson"},
                        tool_call_id="c1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="完成")])

    agent = pai_mod.build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=pai_mod.AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    assert "关系图重建失败" in texts
    assert "知识已保存" in texts
    assert result.output == "完成"  # 主调用未被中断
    # 页面确实写入了
    assert (tmp_path / "memory" / "lessons" / "降级测试.md").exists()
