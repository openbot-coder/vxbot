"""#6/#8 补充验收：worklog 工具回路、context 精确分支与 bash handle。"""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.memory import worklog
from vxbot.agent.pai import AgentDeps, _context_fraction, build_agent


def make_cfg(tmp_path):
    return SimpleNamespace(
        api_key="sk-test",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=5,
        bash_timeout=60,
        output_limit=50,
        workdir=str(tmp_path),
        state_dir=tmp_path,
        agent_shell="powershell" if os.name == "nt" else "bash",
        wiki_stale_days=90,
        wiki_min_trust="unverified",
        compaction_fraction=0.85,
        context_window=100000,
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


def run_tool(tool, args, cfg, deps=None):
    script = [
        ModelResponse(parts=[ToolCallPart(tool_name=tool, args=args, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    seen = []

    def scripted(messages, info):
        seen.append(1)
        return script[min(len(seen) - 1, 1)]

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=deps or AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    return texts


def test_worklog_tools_via_agent(tmp_path):
    cfg = make_cfg(tmp_path)
    worklog.append_result(tmp_path, "scope1", "bash", "alpha needle here")
    texts = run_tool("search_work_log", {"query": "needle"}, cfg, AgentDeps(cfg=cfg, scope="scope1"))
    assert "needle" in texts

    meta = worklog.append_result(tmp_path, "scope1", "bash", "line1\nline2")
    texts = run_tool("read_work_log", {"id": meta["id"]}, cfg, AgentDeps(cfg=cfg, scope="scope1"))
    assert "line1" in texts

    # 空分支
    texts = run_tool("search_work_log", {"query": "zzz"}, cfg, AgentDeps(cfg=cfg, scope="scope1"))
    assert "未找到" in texts
    texts = run_tool("read_work_log", {"id": "nope"}, cfg, AgentDeps(cfg=cfg, scope="scope1"))
    assert "未找到" in texts


def test_bash_adds_worklog_handle(tmp_path):
    cfg = make_cfg(tmp_path)
    # 输出超过 output_limit（50 字符）才触发 WorkLog；命令需跨平台（POSIX 用 bash，Windows 用 powershell）
    command = "Write-Output ('x' * 200)" if os.name == "nt" else "printf 'x%.0s' $(seq 1 200)"
    texts = run_tool("bash", {"command": command, "description": "测试"}, cfg, AgentDeps(cfg=cfg))
    assert "WorkLog" in texts and "read_work_log" in texts


def test_context_fraction_exact(tmp_path):
    cfg = make_cfg(tmp_path)

    class FakeCtx:
        context_window_used = 0.66
        messages = []

    assert _context_fraction(FakeCtx(), AgentDeps(cfg=cfg)) == 0.66


def test_worklog_search_top_k_break(tmp_path):
    for i in range(10):
        worklog.append_result(tmp_path, "s", "bash", f"hit {i}")
    hits = worklog.search_work_log(tmp_path, "s", "hit", top_k=3)
    assert len(hits) == 3


def test_summarize_empty_parts():
    """主模型摘要：无内容时回退（覆盖 compaction.py 的空分支）。"""
    from vxbot.agent.context import compact as compaction

    class Agent:
        async def run(self, prompt):
            raise AssertionError("不应调用")

    assert asyncio.run(compaction.summarize_omitted(Agent(), [SimpleNamespace(parts=[])])) is None
