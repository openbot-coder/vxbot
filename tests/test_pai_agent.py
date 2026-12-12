"""v0.5.0 Phase 0 冒烟：pydantic-ai 骨架的 bash 工具调用回路（FunctionModel 脚本回放）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.pai import AgentDeps, build_agent, build_model


def make_cfg(state_dir, **overrides):
    values = {
        "api_key": "sk-test",
        "base_url": None,
        "model": "fast",
        "provider_name": "openai",
        "temperature": 0,
        "max_steps": 5,
        "bash_timeout": 60,
        "output_limit": 8000,
        "workdir": str(state_dir),
        "state_dir": state_dir,
        "agent_shell": "auto",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_pai_bash_tool_flow(tmp_path):
    """function calling 回路等价：工具被调用、真执行、结果回填、最终文本收尾。"""
    cfg = make_cfg(tmp_path)
    script = [
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="bash",
                    args={"command": "echo vxbot-shell-ok", "description": "打印标记"},
                    tool_call_id="c1",
                )
            ]
        ),
        ModelResponse(parts=[TextPart(content="任务完成")]),
    ]
    seen: list = []

    def scripted(messages, info):
        seen.append(list(messages))
        return script[min(len(seen) - 1, len(script) - 1)]

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = agent.run_sync("做个任务", deps=AgentDeps(cfg=cfg))

    assert result.output == "任务完成"
    parts = [p for m in result.all_messages() for p in getattr(m, "parts", [])]
    calls = [p for p in parts if isinstance(p, ToolCallPart)]
    assert calls and calls[0].tool_name == "bash"
    tool_text = "\n".join(str(getattr(p, "content", "")) for p in parts)
    assert "vxbot-shell-ok" in tool_text  # 命令真的跑过 shell 并回填输出


def test_build_model_openai_compatible(tmp_path):
    cfg = make_cfg(tmp_path, base_url="https://api.example.com/v1")
    model = build_model(cfg)
    assert model.model_name == "fast"


def test_build_model_dispatches_native_providers(tmp_path):
    """anthropic / google 走原生 SDK；其余名字按 OpenAI 兼容端点（v0.4 行为）。"""
    model = build_model(make_cfg(tmp_path, provider_name="anthropic", model="claude-x"))
    assert type(model).__name__ == "AnthropicModel" and model.model_name == "claude-x"

    model = build_model(make_cfg(tmp_path, provider_name="google", model="gemini-x"))
    assert type(model).__name__ == "GoogleModel" and model.model_name == "gemini-x"

    model = build_model(make_cfg(tmp_path, provider_name="deepseek", model="ds-x", base_url="https://api.deepseek.com"))
    assert type(model).__name__ == "OpenAIChatModel" and model.model_name == "ds-x"


def test_build_agent_compaction_threshold_uses_context_window(tmp_path):
    """自定义模型名无 profile 时，裁剪阈值必须带 context_window，否则不触发裁剪。"""
    from pydantic_ai.capabilities import CompactionThreshold

    def find_threshold(agent):
        root = agent.root_capability
        if isinstance(root, CompactionThreshold):
            return root
        for cap in getattr(root, "capabilities", None) or []:
            if isinstance(cap, CompactionThreshold):
                return cap
        raise AssertionError("CompactionThreshold not found")

    cfg = make_cfg(tmp_path, context_window=128_000)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    threshold = find_threshold(agent)
    assert threshold.context_window == 128_000
    assert threshold.fraction == 0.85

    cfg_default = make_cfg(tmp_path)
    agent = build_agent(cfg_default, model=FunctionModel(function=lambda m, i: None))
    threshold = find_threshold(agent)
    assert threshold.context_window == 100_000_000


def test_harness_captures_thinking_into_progress(tmp_path):
    """模型 ThinkingPart 进入 last_thinking，并随工具进度一并上报。"""
    from pydantic_ai.messages import ThinkingPart

    events = []
    script_thinking = "应该先查端口占用"

    calls = []

    def scripted(messages, info):
        calls.append(1)
        if len(calls) == 1:
            return ModelResponse(
                parts=[
                    ThinkingPart(content=script_thinking),
                    ToolCallPart(
                        tool_name="bash", args={"command": "echo hi", "description": "跑一下"}, tool_call_id="c1"
                    ),
                ]
            )
        return ModelResponse(parts=[TextPart(content="完成")])

    cfg = make_cfg(tmp_path)
    result = asyncio.run(
        build_agent(cfg, model=FunctionModel(function=scripted)).run(
            "任务", deps=AgentDeps(cfg=cfg, on_progress=events.append)
        )
    )
    assert result.output
    thinking_events = [e for e in events if e.get("thinking")]
    assert thinking_events and all(e["thinking"] == script_thinking for e in thinking_events)


# ── wiki 工具（阶段 1） ───────────────────────────────────────────────────


def _wiki_cfg(state_dir, **overrides):
    base = {
        "wiki_enabled": True,
        "wiki_dir": "",
        "wiki_stale_days": 90,
        "wiki_min_trust": "unverified",
    }
    base.update(overrides)
    return make_cfg(state_dir, **base)


def test_build_instructions_wiki_clause(tmp_path):
    from vxbot.agent.pai import build_instructions

    p = build_instructions("bash")
    for name in ("web_search", "web_fetch", "subagent", "str_replace", "read_file", "grep"):
        assert name in p  # 基础/联网/subagent 工具始终可用
    for wiki_name in ("remember", "recall", "reflex"):
        assert wiki_name not in p  # wiki 专用工具未启用时不出现

    p = build_instructions("bash", wiki_enabled=True)
    for name in ("remember", "recall", "reflex"):
        assert name in p
    for old in ("wiki_ingest", "wiki_query", "wiki_lint", "wiki_graph"):
        assert old not in p


def test_wiki_tool_registration_and_disabled(tmp_path):
    base = {
        "ls",
        "read_file",
        "glob",
        "grep",
        "write_file",
        "str_replace",
        "web_search",
        "web_fetch",
        "subagent",
        "bash",
    }
    cfg_off = make_cfg(tmp_path)
    agent_off = build_agent(cfg_off, model=FunctionModel(function=lambda m, i: None))
    assert set(agent_off._function_toolset.tools) == base

    cfg_on = _wiki_cfg(tmp_path)
    agent_on = build_agent(cfg_on, model=FunctionModel(function=lambda m, i: None))
    assert set(agent_on._function_toolset.tools) == base | {"remember", "recall", "reflex"}
    # wiki_dir 显式路径分支
    custom = tmp_path / "custom-wiki"
    cfg_custom = _wiki_cfg(tmp_path, wiki_dir=str(custom), wiki_stale_days=0)
    from vxbot.agent.pai import _wiki_bundle

    assert _wiki_bundle(cfg_custom) == custom and custom.is_dir()
    assert _wiki_bundle(cfg_off) is None


def _run_tool_script(tool_name: str, args: dict, tmp_path, cfg=None):
    """用 FunctionModel 首轮调用指定工具，次轮收尾；返回最终输出与全部消息文本。"""
    cfg = cfg or _wiki_cfg(tmp_path)
    script = [
        ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=args, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    seen = []

    def scripted(messages, info):
        seen.append(1)
        return script[min(len(seen) - 1, len(script) - 1)]

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg)))
    texts = []
    for m in result.all_messages():
        for p in getattr(m, "parts", []):
            texts.append(str(getattr(p, "content", "")))
    return result.output, "\n".join(texts)


def test_wiki_remember_tool_writes_page_and_graph(tmp_path):
    out, texts = _run_tool_script(
        "remember",
        {
            "title": "工具写入的知识",
            "content": "这是工具写入的正文内容。",
            "t": "lesson",
            "description": "测试",
            "tags": ["tool"],
            "source": "raw/x.md",
            "verified_by": "human:vex",
        },
        tmp_path,
    )
    assert out == "完成" and "[新建]" in texts and "graph:" in texts
    assert (tmp_path / "wiki" / "lessons" / "工具写入的知识.md").exists()
    assert (tmp_path / "wiki" / "graph.json").exists()


def test_wiki_recall_tool_returns_hits(tmp_path):
    cfg = _wiki_cfg(tmp_path)
    from vxbot.agent import wiki as wiki_mod

    wiki_mod.write_page(
        wiki_mod.wiki_root(tmp_path), "fact", "查询目标", "正文", description="关键词 alpha", tags=["alpha"]
    )
    out, texts = _run_tool_script("recall", {"question": "alpha"}, tmp_path, cfg=cfg)
    assert out == "完成" and "查询目标" in texts


def test_wiki_reflex_tool_reports(tmp_path):
    out, texts = _run_tool_script("reflex", {}, tmp_path)
    assert out == "完成" and "lint:" in texts


def test_run_agent_save_conflict_is_nonfatal(tmp_path, monkeypatch):
    """同 scope 并发保存冲突时，结果仍返回给用户，不冒泡成「任务执行异常」。"""
    from pydantic_ai.conversation_store import ConversationConflict

    from vxbot.agent.core import run_agent
    from vxbot.agent.session import SQLiteConversationStore

    cfg = make_cfg(tmp_path)
    model = FunctionModel(function=lambda messages, info: ModelResponse(parts=[TextPart(content="任务完成")]))

    async def boom_save(self, conversation, *, scope=None):
        raise ConversationConflict("c1")

    monkeypatch.setattr(SQLiteConversationStore, "save", boom_save)
    out = asyncio.run(run_agent("并发冲突测试", cfg, model=model))
    assert "任务完成" in out
    assert "会话保存失败" in out
