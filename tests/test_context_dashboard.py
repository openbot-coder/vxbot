"""#8 可观测性验收：context% 仪表、压缩事件、compact 工具与节流绕过。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.pai import AgentDeps, build_agent
from vxbot.im.wecom.bridge import StreamSession, format_progress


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
        web_proxy="",
        web_timeout=30,
        web_search_engine="bing",
        web_max_bytes=1024,
        web_max_chars=1000,
        web_allow_local=False,
        subagent_max_steps=20,
    )


def test_format_progress_shows_context_fraction():
    text = format_progress({"phase": "waiting_model", "turn": 2, "context_fraction": 0.73}, 0.0)
    assert "context: 73%" in text


def test_compaction_phases_in_progress_map():
    from vxbot.im.wecom.bridge import PROGRESS_PHASES

    assert "正在压缩" in PROGRESS_PHASES["compacting"]
    assert "压缩完成" in PROGRESS_PHASES["compacted"]


def test_compact_tool_requests_compaction(tmp_path):
    events = []

    def script(messages, info):
        if any(isinstance(getattr(p, "tool_name", None), str) for m in messages for p in getattr(m, "parts", [])):
            if any(str(getattr(p, "tool_name", "")) == "compact" for m in messages for p in getattr(m, "parts", [])):
                return ModelResponse(parts=[TextPart(content="完成")])
        if not any(getattr(p, "part_kind", "") == "tool-call" for m in messages for p in getattr(m, "parts", [])):
            return ModelResponse(
                parts=[ToolCallPart(tool_name="compact", args={"focus": "保留目标"}, tool_call_id="c1")]
            )
        return ModelResponse(parts=[TextPart(content="完成")])

    cfg = make_cfg(tmp_path)
    deps = AgentDeps(cfg=cfg, on_progress=events.append)
    agent = build_agent(cfg, model=FunctionModel(function=script))
    result = asyncio.run(agent.run("任务", deps=deps))
    assert result.output == "完成"
    assert any(e.get("phase") == "compacting" and e.get("bypass") for e in events)


def test_progress_bypass_resets_throttle():
    """bypass 事件重置节流窗口，可立即发送。"""
    from vxbot.im.wecom.bridge import WeComBridge

    bridge = object.__new__(WeComBridge)
    bridge.PROGRESS_MIN_INTERVAL = 5.0
    bridge._now = lambda: 100.0
    bridge._start_progress_send = lambda session: None

    session = StreamSession(frame=None, stream_id="s", opened_at=0.0)
    session.last_progress_at = 99.0  # 1 秒前刚发过，普通进度会被节流
    bridge._progress(session, "普通进度")
    assert session.pending_progress == "普通进度"  # pending 仍更新

    session.last_progress_at = 99.0
    bridge._progress(session, "压缩完成", bypass=True)
    assert session.last_progress_at == 0.0  # 节流窗口被重置
