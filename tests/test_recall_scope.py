"""#7 recall 增强验收：scope 限定 + 跨会话召回标注。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.pai import AgentDeps, build_agent


def make_cfg(tmp_path):
    return SimpleNamespace(
        api_key="sk-test",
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
        context_window=100000,
        max_import_rounds=100,
        min_keep_rounds=50,
    )


class FakeStore:
    def __init__(self):
        self.calls = []

    def search(self, question, scope=None, limit=5):
        self.calls.append((question, scope, limit))
        return [
            {"scope": "bot:chat1", "snippet": "本会话的结论 A"},
            {"scope": "bot:chat2", "snippet": "其它会话的结论 B"},
        ]


def run_recall(tmp_path, args, store, scope="bot:chat1"):
    cfg = make_cfg(tmp_path)
    script = [
        ModelResponse(parts=[ToolCallPart(tool_name="recall", args=args, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    seen = []

    def scripted(messages, info):
        seen.append(1)
        return script[min(len(seen) - 1, 1)]

    deps = AgentDeps(cfg=cfg, store=store, scope=scope)
    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=deps))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    return texts


def test_recall_default_scope(tmp_path):
    store = FakeStore()
    texts = run_recall(tmp_path, {"question": "结论"}, store, scope="bot:chat1")
    assert store.calls[0][1] == "bot:chat1"  # 默认限定当前 scope
    assert "本会话" in texts and "其它会话" in texts


def test_recall_all_sessions(tmp_path):
    store = FakeStore()
    texts = run_recall(tmp_path, {"question": "结论", "all_sessions": True}, store)
    assert store.calls[0][1] is None  # 跨会话搜索
    assert "其它会话" in texts


def test_recall_explicit_scope(tmp_path):
    store = FakeStore()
    run_recall(tmp_path, {"question": "结论", "scope": "bot:chat2"}, store)
    assert store.calls[0][1] == "bot:chat2"
