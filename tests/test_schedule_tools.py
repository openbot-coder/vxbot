"""定时任务工具与接线验收：schedule_job/cancel/list、企微 sender、events 持久化、scheduler 分支。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from tests._cm import tool_script_message
from vxbot.bus import EventBus
from vxbot.bus.events import EventStore
from vxbot.plugins.scheduler import SchedulerPlugin, get_current_scheduler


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
        plugins=[],
        event_backend="inprocess",
        nats_url="nats://x",
        wecom_bot_id="",
        wecom_secret="",
        wecom_admin_userid="admin1",
        wecom_reconnect_delay=5,
        wecom_heartbeat=30,
        wecom_ws_url="wss://x",
    )


def run_tool(name, args, cfg, deps=None, tmp_path=None):
    from vxbot.agent.pai import AgentDeps, build_agent

    script = tmp_path / "job.py"
    script.write_text("print('hi')", encoding="utf-8")
    args = dict(args)
    if name == "schedule_job":
        args.setdefault("py_script_path", str(script))
        args.setdefault("kwargs", {"at": time.time() + 3600})

    calls = {"n": 0}

    def scripted(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return tool_script_message(name, args)
        return ModelResponse(parts=[TextPart(content="完成")])

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=deps or AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    return texts


def test_schedule_tool_creates_via_global(tmp_path):
    from vxbot.agent.pai import AgentDeps

    cfg = make_cfg(tmp_path)
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
    texts = run_tool(
        "schedule_job",
        {"type": "once", "name": "t1", "kwargs": {"at": time.time() + 100}},
        cfg,
        AgentDeps(cfg=cfg, scheduler=plugin),
        tmp_path,
    )
    assert "已创建定时任务" in texts and "t1" in texts
    assert any(j.name == "t1" for j in plugin.list_jobs())


def test_schedule_tool_errors(tmp_path):
    from vxbot.agent.pai import AgentDeps

    cfg = make_cfg(tmp_path)
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)

    # 无 scheduler（全局可能有残留，显式设 None 且 monkeypatch 全局）
    import vxbot.plugins.scheduler as smod

    orig = smod._current_scheduler
    try:
        smod._current_scheduler = None
        texts = run_tool("schedule_job", {"type": "once", "name": "x"}, cfg, AgentDeps(cfg=cfg), tmp_path)
        assert "未启用" in texts
    finally:
        smod._current_scheduler = orig

    # create 返回错误
    texts = run_tool("schedule_job", {"type": "bad", "name": "x"}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "错误" in texts


def test_cancel_and_list_tools(tmp_path):
    from vxbot.agent.pai import AgentDeps

    cfg = make_cfg(tmp_path)
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
    plugin.create("once", "j1", str(tmp_path / "job.py"), {"at": 12345}) if (tmp_path / "job.py").exists() else None
    (tmp_path / "job.py").write_text("print(1)", encoding="utf-8")
    plugin.create("once", "j1", str(tmp_path / "job.py"), {"at": 12345})

    texts = run_tool("list_schedules", {}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "j1" in texts and "schedule" not in texts.lower() or "j1" in texts

    texts = run_tool("cancel_schedule", {"name": "j1"}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "已取消" in texts

    texts = run_tool("cancel_schedule", {}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "需提供" in texts

    texts = run_tool("cancel_schedule", {"id": "nope"}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "未找到" in texts


def test_list_empty(tmp_path):
    from vxbot.agent.pai import AgentDeps

    cfg = make_cfg(tmp_path)
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
    texts = run_tool("list_schedules", {}, cfg, AgentDeps(cfg=cfg, scheduler=plugin), tmp_path)
    assert "暂无" in texts


def test_wecom_bridge_sender(tmp_path):
    """企微出站 sender 已随遗留 WeComPlugin 删除，收敛到 WeComBridge.send_text。"""
    from vxbot.im.wecom.bridge import WeComBridge

    cfg = make_cfg(tmp_path)
    bus = EventBus()
    bridge = WeComBridge(cfg, bus)

    sent = []

    async def fake_send(target, body):
        sent.append((target, body))
        return True

    bridge._send_proactive = fake_send
    out = asyncio.run(bridge.send_text("hello", "chat1"))
    assert "已发送" in out and sent[0][0] == "chat1"

    # 无目标（无 chatid、无 admin_userid、allow_from 非唯一项）
    cfg.wecom_admin_userid = ""
    cfg.wecom_allow_from = ""
    out2 = asyncio.run(bridge.send_text("hello"))
    assert "错误" in out2


def test_events_save_load_delete(tmp_path):
    store = EventStore(tmp_path / "e.db")
    try:
        data = {
            "id": "abc",
            "name": "n",
            "kind": "once",
            "kwargs": {"at": 123},
            "py_script_path": "a.py",
            "mode": "notify",
            "on_error": "silent",
            "remark": "r",
            "start_time": None,
            "end_time": None,
            "target": "wecom:u",
            "enabled": True,
            "last_run": 0,
            "run_count": 0,
            "created_at": time.time(),
        }
        store.save_job(data)
        jobs = store.load_jobs()
        assert jobs and jobs[0]["id"] == "abc" and jobs[0]["kwargs"] == {"at": 123}
        assert store.delete_job("abc") is True
        assert store.load_jobs() == []
    finally:
        store.close()


def test_get_current_scheduler(tmp_path):
    """SchedulerPlugin 构造即登记为进程当前调度器（工具层经它访问），不依赖用例执行顺序。"""
    import vxbot.plugins.scheduler as smod

    orig = smod._current_scheduler
    try:
        plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
        assert get_current_scheduler() is plugin
    finally:
        smod._current_scheduler = orig
