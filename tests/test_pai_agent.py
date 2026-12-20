"""v0.5.0 Phase 0 冒烟：pydantic-ai 骨架的 bash 工具调用回路（FunctionModel 脚本回放）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from tests._stream_helper import streamable_model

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
    """自定义模型名无 profile 时，裁剪阈值必须带 context_window，否则不触发裁剪。

    压缩层已迁至官方 harness：FallbackCompaction 承载 context_window/max_fraction。
    """
    from pydantic_ai_harness.compaction import FallbackCompaction

    def find_fallback(agent):
        def walk(cap):
            if isinstance(cap, FallbackCompaction):
                return cap
            for sub in getattr(cap, "capabilities", None) or []:
                found = walk(sub)
                if found is not None:
                    return found
            return None

        found = walk(agent.root_capability)
        if found is None:
            raise AssertionError("FallbackCompaction not found")
        return found

    cfg = make_cfg(tmp_path, context_window=128_000)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    fallback = find_fallback(agent)
    assert fallback.context_window == 128_000
    assert fallback.max_fraction == 0.85

    cfg_default = make_cfg(tmp_path)
    agent = build_agent(cfg_default, model=FunctionModel(function=lambda m, i: None))
    fallback = find_fallback(agent)
    assert fallback.context_window == 128000


def test_compaction_fallback_chain_has_local_fallback(tmp_path):
    """摘要模型失败时须能降级：fallback_chain 最后一个策略不含 SummarizingCompaction。

    回归 issue：FallbackCompaction 直接调 TieredCompaction.compact() 不传 skip_on，
    摘要 tier 抛 UnexpectedModelBehavior(retries 耗尽) 时若无下一个策略便冒泡到
    run_agent，导致整个任务失败。兜底策略（纯本地 tier）保证任务不中断。
    """
    from pydantic_ai_harness.compaction import FallbackCompaction, SummarizingCompaction, TieredCompaction

    def find_fallback(agent):
        def walk(cap):
            if isinstance(cap, FallbackCompaction):
                return cap
            for sub in getattr(cap, "capabilities", None) or []:
                found = walk(sub)
                if found is not None:
                    return found
            return None
        found = walk(agent.root_capability)
        assert found is not None, "FallbackCompaction not found"
        return found

    # 默认开启摘要：优先含摘要策略 + 纯本地兜底策略
    agent = build_agent(make_cfg(tmp_path), model=FunctionModel(function=lambda m, i: None))
    chain = find_fallback(agent).fallback_chain
    assert len(chain) == 2
    assert all(isinstance(s, TieredCompaction) for s in chain)
    assert any(isinstance(t, SummarizingCompaction) for t in chain[0].tiers), "首个策略应含摘要 tier"
    assert not any(isinstance(t, SummarizingCompaction) for t in chain[-1].tiers), "兜底策略不应调用模型摘要"

    # 关闭摘要：只保留一个纯本地策略（无摘要失败风险，无需兜底）
    agent = build_agent(make_cfg(tmp_path, compaction_summary=False), model=FunctionModel(function=lambda m, i: None))
    chain = find_fallback(agent).fallback_chain
    assert len(chain) == 1
    assert not any(isinstance(t, SummarizingCompaction) for t in chain[0].tiers)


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
        "wiki_dir": "",
        "wiki_stale_days": 90,
        "wiki_min_trust": "unverified",
    }
    base.update(overrides)
    return make_cfg(state_dir, **base)


def test_build_instructions_memory_clause(tmp_path):
    from vxbot.agent.pai import build_instructions

    # harness 迁移后：工具 schema 由框架自动注入，instructions 不再逐个列举工具名，
    # 只保留 memory 索引注入与按需加载技能的说明。
    p = build_instructions("bash")
    assert "memory" in p and "index.md" in p and "500" in p
    assert "use_skill" in p and "schedule-jobs" in p
    assert "remember/recall/reflex" in p
    for old in ("wiki_ingest", "wiki_query", "wiki_lint", "wiki_graph"):
        assert old not in p


def test_build_instructions_long_reply_uses_html_file_not_html_text(tmp_path):
    from vxbot.agent.pai import build_instructions

    p = build_instructions("bash")
    assert "不要把 HTML 源码贴在消息里" in p
    assert "write_file" in p and "send_user_file" in p
    assert "超过 500 字" in p and "无 IM 通道" in p
    assert "改用 HTML 格式回复客户" not in p


def test_memory_tool_registration(tmp_path):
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
        "ask_user_question",
        "send_user_file",
        "compact",
        "search_work_log",
        "read_work_log",
        "schedule_job",
        "cancel_schedule",
        "list_schedules",
        "switch_model",
    }
    cfg = make_cfg(tmp_path)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert set(agent._function_toolset.tools) == base | {"remember", "recall", "reflex", "use_skill"}
    # wiki_dir 显式路径分支
    custom = tmp_path / "custom-wiki"
    cfg_custom = _wiki_cfg(tmp_path, wiki_dir=str(custom), wiki_stale_days=0)
    from vxbot.agent.pai import _wiki_bundle

    assert _wiki_bundle(cfg_custom) == custom and custom.is_dir()
    assert _wiki_bundle(make_cfg(tmp_path)) == tmp_path / "memory"


def _run_tool_script(tool_name: str, args: dict, tmp_path, cfg=None, store=None):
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
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg, store=store)))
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
    assert (tmp_path / "memory" / "lessons" / "工具写入的知识.md").exists()
    assert (tmp_path / "memory" / "graph.json").exists()


def test_wiki_recall_tool_returns_hits(tmp_path):
    cfg = _wiki_cfg(tmp_path)
    from vxbot.agent.memory import wiki as wiki_mod

    wiki_mod.write_page(
        wiki_mod.memory_root(tmp_path), "fact", "查询目标", "正文", description="关键词 alpha", tags=["alpha"]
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
    from vxbot.agent.memory.session import SQLiteConversationStore

    cfg = make_cfg(tmp_path)
    model = streamable_model(lambda messages, info: ModelResponse(parts=[TextPart(content="任务完成")]))

    async def boom_save(self, conversation, *, scope=None):
        raise ConversationConflict("c1")

    monkeypatch.setattr(SQLiteConversationStore, "save", boom_save)
    out = asyncio.run(run_agent("并发冲突测试", cfg, model=model))
    assert "任务完成" in out
    assert "会话保存失败" in out


def test_index_injector_process_history(tmp_path):
    """每轮注入 index.md 前 500 行；内容不变不动（护缓存），变了原地替换。"""
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from vxbot.agent.memory import wiki as wiki_mod
    from vxbot.agent.pai import INDEX_MARKER, make_index_injector

    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    (root / "index.md").write_text("# Memory 索引\n- [[facts/a]] A", encoding="utf-8")
    injector = make_index_injector(root)

    base = [ModelRequest(parts=[UserPromptPart(content="任务")])]
    once = injector(base)
    assert len(once) == 2 and INDEX_MARKER in str(once[0])  # 注入在最前
    twice = injector(once)
    assert twice is once  # 内容未变且仍在最前，返回原列表

    (root / "index.md").write_text("# Memory 索引\n- [[facts/b]] B", encoding="utf-8")
    changed = injector(twice)
    assert "[[facts/b]]" in str(changed[0]) and "[[facts/a]]" not in str(changed[0])
    assert len(changed) == 2  # 不累积


def test_index_injector_moves_to_end(tmp_path):
    """历史中残留的旧注入点每轮被移到最前，避免高频变更打穿历史 cache。"""
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from vxbot.agent.memory import wiki as wiki_mod
    from vxbot.agent.pai import INDEX_MARKER, make_index_injector

    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    (root / "index.md").write_text("# Memory 索引\n- [[facts/a]] A", encoding="utf-8")
    injector = make_index_injector(root)
    old_injection = ModelRequest(parts=[UserPromptPart(content=f"{INDEX_MARKER}\n旧内容")])
    messages = [
        ModelRequest(parts=[UserPromptPart(content="任务")]),
        old_injection,
        ModelRequest(parts=[UserPromptPart(content="后续消息")]),
    ]

    out = injector(messages)

    assert len(out) == 3  # 旧注入被删除，新注入追加，总数不变
    assert INDEX_MARKER in str(out[0]) and "旧内容" not in str(out[0])
    assert "任务" in str(out[1]) and "后续消息" in str(out[2])


def test_remember_warns_near_index_limit(tmp_path, monkeypatch):
    from vxbot.agent.memory import wiki as wiki_mod

    monkeypatch.setattr(wiki_mod, "index_line_count", lambda bundle: 460)
    _out, texts = _run_tool_script("remember", {"title": "提醒测试", "content": "正文"}, tmp_path)
    assert "index.md 已有 460 行" in texts and "read_file" in texts


def test_index_injector_skips_when_empty_or_disabled(tmp_path):
    from pydantic_ai.messages import ModelRequest, UserPromptPart

    from vxbot.agent.memory import wiki as wiki_mod
    from vxbot.agent.pai import make_index_injector

    messages = [ModelRequest(parts=[UserPromptPart(content="任务")])]
    assert make_index_injector(None)(messages) is messages
    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    (root / "index.md").write_text("   \n", encoding="utf-8")
    assert make_index_injector(root)(messages) is messages


def test_truncate_by_rounds_keeps_head_and_tail():
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    from vxbot.agent.pai import truncate_by_rounds

    msgs = []
    for i in range(102):
        msgs.append(ModelRequest(parts=[UserPromptPart(content=f"任务{i}")]))
        msgs.append(ModelResponse(parts=[TextPart(content=f"回复{i}")]))

    out = truncate_by_rounds(msgs, 100, 50)
    text = str(out)

    assert "任务0" in text  # 头部原始任务保留
    assert "省略 51 轮" in text  # 102 - 1 - 50 = 51
    assert "任务52" in text  # 最近 50 轮保留
    assert "任务51" not in text  # 中间被截
    assert len(out) == 2 + 1 + 100  # 头部2 + 提示1 + 尾部100


def test_truncate_by_rounds_noop_within_limit():
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    from vxbot.agent.pai import truncate_by_rounds

    msgs = [
        ModelRequest(parts=[UserPromptPart(content="任务0")]),
        ModelResponse(parts=[TextPart(content="回复0")]),
    ]
    assert truncate_by_rounds(msgs, 100, 50) is msgs


def test_truncate_by_rounds_noop_when_min_exceeds_history():
    """min_rounds 大于可截断轮数时不截断（防御分支）。"""
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    from vxbot.agent.pai import truncate_by_rounds

    msgs = []
    for i in range(4):
        msgs.append(ModelRequest(parts=[UserPromptPart(content=f"任务{i}")]))
        msgs.append(ModelResponse(parts=[TextPart(content=f"回复{i}")]))
    assert truncate_by_rounds(msgs, 1, 5) is msgs


def test_recall_includes_session_search_hits(tmp_path):
    """recall 同时返回 memory 知识与 SQLite FTS 会话历史命中。"""
    from pydantic_ai.conversation import Conversation
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    from vxbot.agent.memory.session import SQLiteConversationStore

    store = SQLiteConversationStore(tmp_path / "sessions.db")
    conv = Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="关键词 XYZFTS 的历史记录")]),
            ModelResponse(parts=[TextPart(content="已记录")]),
        ]
    )
    asyncio.run(store.save(conv, scope="test"))
    _out, texts = _run_tool_script("recall", {"question": "XYZFTS"}, tmp_path, store=store)
    assert "会话历史命中（SQLite FTS）" in texts
    assert "XYZFTS" in texts
    store.close()


def test_recall_no_session_hits(tmp_path):
    """会话库无命中时只返回 memory 结果。"""
    from vxbot.agent.memory.session import SQLiteConversationStore

    store = SQLiteConversationStore(tmp_path / "sessions.db")
    _out, texts = _run_tool_script("recall", {"question": "不存在的关键词 ABCXYZ"}, tmp_path, store=store)
    assert "会话历史命中" not in texts
    store.close()


def test_store_append_only_after_round_trim(tmp_path):
    """轮次截断只作用于模型视图；SQLite 会话历史始终 append-only。"""
    from pydantic_ai.messages import ModelResponse, TextPart

    from vxbot.agent.memory import wiki as wiki_mod
    from vxbot.agent.memory.session import SQLiteConversationStore, load_latest
    from vxbot.agent.pai import build_agent

    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    store = SQLiteConversationStore(tmp_path / "sessions.db")
    cfg = make_cfg(tmp_path, wiki_dir=str(root))
    cfg.max_import_rounds = 2
    cfg.min_keep_rounds = 1

    def model(messages, info):
        return ModelResponse(parts=[TextPart(content="回复")])

    agent = build_agent(cfg, model=FunctionModel(function=model))

    async def scenario():
        counts = []
        for i in range(4):
            conv = await load_latest(store, "scope")
            r = await agent.run(f"任务{i}", deps=AgentDeps(cfg=cfg), conversation=conv)
            await store.save(r, scope="scope")
            records = await store.read_records(scope="scope")
            loaded = await store.load(records[0].conversation_id, scope="scope")
            counts.append(len(loaded.messages))
        return counts

    counts = asyncio.run(scenario())
    assert counts == sorted(counts) and counts[-1] > counts[0]  # 只增不减
    store.close()


def test_use_skill_tool_loads_body_and_logs(tmp_path):
    """use_skill 返回去 frontmatter 正文 + 资源路径，并写调用日志。"""
    import json

    from vxbot.agent.memory import wiki as wiki_mod

    cfg = _wiki_cfg(tmp_path)
    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    path = root / "skills" / "deploy-guide.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        wiki_mod.render_frontmatter({"type": "skill", "title": "deploy-guide", "description": "何时用：部署时"})
        + "\n## Trigger Conditions\n\n部署时\n\n## Actions\n\n1. 跑 deploy\n",
        encoding="utf-8",
    )
    (root / "skills" / "scripts").mkdir(exist_ok=True)
    (root / "skills" / "scripts" / "deploy-guide_run.py").write_text("print(1)", encoding="utf-8")

    _out, texts = _run_tool_script("use_skill", {"id": "deploy-guide"}, tmp_path, cfg=cfg)

    assert "## Actions" in texts and "1. 跑 deploy" in texts
    assert "deploy-guide_run.py" in texts
    assert "type:" not in texts  # frontmatter 未进上下文

    log_path = tmp_path / wiki_mod.SKILL_USAGE_LOG
    assert log_path.exists()
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert records and records[-1]["skill"] == "deploy-guide" and records[-1]["ok"] is True


def test_use_skill_tool_bad_id_logs_failure(tmp_path):
    """不存在的 skill 返回错误提示并记录失败。"""
    import json

    from vxbot.agent.memory import wiki as wiki_mod

    cfg = _wiki_cfg(tmp_path)
    _out, texts = _run_tool_script("use_skill", {"id": "not-exist"}, tmp_path, cfg=cfg)
    assert "无法加载" in texts
    log_path = tmp_path / wiki_mod.SKILL_USAGE_LOG
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert records[-1]["skill"] == "not-exist" and records[-1]["ok"] is False


def test_remember_write_failure_degrades(tmp_path, monkeypatch):
    """issue #9：memory 写入失败时降级返回提示，不抛异常终止主流程。"""
    from vxbot.agent.memory import wiki as wiki_mod

    def boom(*args, **kwargs):
        raise FileNotFoundError("simulated tmp race")

    monkeypatch.setattr(wiki_mod, "write_page", boom)
    _out, texts = _run_tool_script("remember", {"title": "测试", "content": "正文"}, tmp_path)
    assert "记忆写入失败" in texts
    assert "FileNotFoundError" in texts
