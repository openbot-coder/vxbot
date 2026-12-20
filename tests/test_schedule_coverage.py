"""补覆盖：pai 工具全局 scheduler fallback、scheduler 边界分支、cli on_prompt。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.pai import AgentDeps, build_agent
from vxbot.bus import EventBus
from vxbot.bus.events import EventStore
from vxbot.plugins.scheduler import ScheduleJob, SchedulerPlugin, _cron_field_matches


def make_cfg(tmp_path):
    return SimpleNamespace(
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


def run_tool(name, args, cfg, deps):
    calls = {"n": 0}

    def scripted(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args, tool_call_id="c1")])
        return ModelResponse(parts=[TextPart(content="完成")])

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    asyncio.run(agent.run("任务", deps=deps))


def test_pai_global_scheduler_fallback(tmp_path):
    import vxbot.plugins.scheduler as smod

    cfg = make_cfg(tmp_path)
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
    orig = smod._current_scheduler
    try:
        smod._current_scheduler = plugin
        # deps.scheduler=None → 走全局 fallback
        (tmp_path / "job.py").write_text("print(1)", encoding="utf-8")
        run_tool(
            "schedule_job",
            {
                "type": "once",
                "name": "g1",
                "py_script_path": str(tmp_path / "job.py"),
                "kwargs": {"at": time.time() + 100},
            },
            cfg,
            AgentDeps(cfg=cfg),
        )
        run_tool("cancel_schedule", {"name": "g1"}, cfg, AgentDeps(cfg=cfg))
        run_tool("list_schedules", {}, cfg, AgentDeps(cfg=cfg))
    finally:
        smod._current_scheduler = orig


def test_pai_global_scheduler_absent(tmp_path):
    import vxbot.plugins.scheduler as smod

    cfg = make_cfg(tmp_path)
    orig = smod._current_scheduler
    try:
        smod._current_scheduler = None
        run_tool("cancel_schedule", {"name": "x"}, cfg, AgentDeps(cfg=cfg))
        run_tool("list_schedules", {}, cfg, AgentDeps(cfg=cfg))
    finally:
        smod._current_scheduler = orig


def test_scheduler_edge_branches(tmp_path):
    assert _cron_field_matches("abc", 1, 59) is False  # 非数字字段
    assert _cron_field_matches("*/0", 1, 59) is False  # 步长 0

    from vxbot.plugins.scheduler import validate_kwargs

    assert "无效" in str(validate_kwargs("cron", {"expr": "*/x * * * * *"}))

    bus = EventBus()
    store = EventStore(tmp_path / "e.db")
    plugin = SchedulerPlugin(bus, workdir=tmp_path, store=store)
    script = tmp_path / "job.py"
    script.write_text("print(1)", encoding="utf-8")

    _, err = plugin.create("once", "", str(script), {"at": 1})
    assert "name" in err
    _, err2 = plugin.create("once", "b", str(script), {"at": 1}, start_time=200, end_time=100)
    assert "end_time" in err2
    assert plugin.cancel(id="missing") is False

    # 越界路径
    outside = tmp_path.parent / "outside.py"
    outside.write_text("x", encoding="utf-8")
    _, err3 = plugin.create("once", "c", str(outside), {"at": 1})
    assert "无效" in err3

    store.close()


def test_scheduler_once_and_interval_due(tmp_path):
    plugin = SchedulerPlugin(EventBus(), workdir=tmp_path)
    once = ScheduleJob(id="o", name="o", kind="once", kwargs={"at": 100}, py_script_path="a.py")
    assert plugin._due(once, 150) is True
    interval = ScheduleJob(id="i", name="i", kind="interval", kwargs={"seconds": 10}, py_script_path="a.py", last_run=0)
    assert plugin._due(interval, 20) is True
    ScheduleJob(id="c", name="c", kind="cron", kwargs={"expr": "0 0 9 * * *"}, py_script_path="a.py")

    # cron due 分支
    cron_job = ScheduleJob(id="cd", name="cd", kind="cron", kwargs={"expr": "* * * * * *"}, py_script_path="a.py")
    assert plugin._due(cron_job, 100) is True

    # 未知类型
    unknown = ScheduleJob(id="u", name="u", kind="bad", kwargs={}, py_script_path="a.py")
    assert plugin._due(unknown, 100) is False


def test_scheduler_loop_removes_once(tmp_path):
    async def scenario():
        bus = EventBus()
        plugin = SchedulerPlugin(bus, tick=0.01, workdir=tmp_path)
        script = tmp_path / "job.py"
        script.write_text("print('x')", encoding="utf-8")
        job, _ = plugin.create("once", "z", str(script), {"at": time.time() - 1}, mode="notify", target="wecom:u")
        await plugin.start()
        try:
            await asyncio.sleep(0.5)
            assert job.id not in plugin.jobs
        finally:
            await plugin.stop()

    asyncio.run(scenario())


def test_scheduler_on_prompt_callback(tmp_path):
    async def scenario():
        bus = EventBus()
        seen = []

        def cb(prompt, job):
            seen.append((prompt, job.name))

        plugin = SchedulerPlugin(bus, workdir=tmp_path, on_prompt=cb)
        script = tmp_path / "job.py"
        script.write_text("print('data')", encoding="utf-8")
        job, _ = plugin.create("once", "p", str(script), {"at": 1}, mode="prompt")
        await plugin.execute(job)
        await bus.drain()
        assert seen and "data" in seen[0][0] and seen[0][1] == "p"

        async def acb(prompt, job):
            seen.append(("async", job.name))

        plugin2 = SchedulerPlugin(bus, workdir=tmp_path, on_prompt=acb)
        job2, _ = plugin2.create("once", "p2", str(script), {"at": 1}, mode="prompt")
        await plugin2.execute(job2)
        await bus.drain()
        assert ("async", "p2") in seen

    asyncio.run(scenario())


def test_cli_scheduled_prompt_callback(tmp_path):
    """build_plugins 里的 _scheduled_prompt 回调：用 FunctionModel 避免真实 LLM。"""
    from vxbot.cli import build_plugins

    cfg = SimpleNamespace(
        wecom_bot_id="",
        wecom_secret="",
        state_dir=tmp_path,
        workdir=str(tmp_path),
        plugins=[],
        wecom_max_concurrency=2,
        wecom_task_timeout=0,
        api_key="sk-t",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=3,
        bash_timeout=10,
        output_limit=8000,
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
    bus = EventBus()
    build_plugins(cfg, bus)
    scheduler = bus._plugins["scheduler"]
    script = tmp_path / "job.py"
    script.write_text("print('x')", encoding="utf-8")
    job, _ = scheduler.create("once", "c", str(script), {"at": 1}, mode="prompt", target="wecom:u")

    # 直接调用插件的 on_prompt（它就是 cli 注入的 _scheduled_prompt）
    async def scenario():
        out = []
        bus.on("outbound", lambda e: out.append(e))
        await scheduler.on_prompt("test prompt", job)
        await bus.drain()
        # run_agent 会尝试真实模型（FunctionModel 未注入），这里只验证回调不抛错即可

    # 用 monkeypatch 替换 run_agent 以避免真实网络
    import vxbot.cli as cli

    orig = cli.run_agent

    async def fake_run(prompt, cfg, **kw):
        return "LLM 结果"

    cli.run_agent = fake_run
    try:
        asyncio.run(scenario())
    finally:
        cli.run_agent = orig


def test_steer_mode_injects_target_session(tmp_path):
    """steer 模式：插件接受该 mode 并走 on_prompt；cli 回调按 job.target 选会话 scope。

    steer = 后台任务把内容注入既有会话（创建任务时的聊天 scope），agent 带上下文
    处理并回复、历史写回该会话；prompt = 每个任务独立 scheduler:<job.id> 会话。
    """
    bus = EventBus()
    seen = []
    plugin = SchedulerPlugin(bus, workdir=tmp_path, on_prompt=lambda p, j: seen.append(j.mode))
    script = tmp_path / "job.py"
    script.write_text("print('data')", encoding="utf-8")
    job, err = plugin.create(
        "once", "st", str(script), {"at": 1}, mode="steer", target="aib4Yx:single:u1"
    )
    assert err == "" and job is not None
    asyncio.run(plugin.execute(job))
    assert seen == ["steer"]  # steer 与 prompt 一样走 on_prompt（而非直接 outbound）

    # cli 层：steer → scope=job.target；prompt → scope=scheduler:<job.id>
    from vxbot.cli import build_plugins
    import vxbot.agent.core as core_mod

    cfg = make_cfg(tmp_path)
    for k, v in {
        "wecom_bot_id": "",
        "wecom_secret": "",
        "wecom_max_concurrency": 2,
        "wecom_task_timeout": 0,
    }.items():
        if not hasattr(cfg, k):
            setattr(cfg, k, v)
    scopes = []

    async def fake_run(prompt, cfg_, **kw):
        scopes.append(kw.get("scope"))
        return "ok"

    orig = core_mod.run_agent
    core_mod.run_agent = fake_run
    try:
        b2 = EventBus()
        build_plugins(cfg, b2)
        scheduler = b2._plugins["scheduler"]
        sjob, _ = scheduler.create(
            "once", "st2", str(script), {"at": 1}, mode="steer", target="aib4Yx:single:u1"
        )
        pjob, _ = scheduler.create(
            "once", "pr", str(script), {"at": 1}, mode="prompt", target="wecom:u"
        )
        asyncio.run(scheduler.on_prompt("p1", sjob))
        asyncio.run(scheduler.on_prompt("p2", pjob))
    finally:
        core_mod.run_agent = orig
    assert scopes == ["aib4Yx:single:u1", f"scheduler:{pjob.id}"]


def test_dispatcher_registered_before_wecom_sender(tmp_path):
    """根因 A：dispatcher 必须先于 WeComPlugin 注册，否则 sender 静默失败、outbound 被丢弃。"""
    from vxbot.cli import build_plugins

    cfg = make_cfg(tmp_path)
    cfg.wecom_bot_id = "aib4Yx"
    cfg.wecom_secret = "secret"
    cfg.plugins = []
    for k, v in {
        "wecom_reconnect_delay": 1,
        "wecom_heartbeat": 5,
        "wecom_ws_url": "",
        "wecom_max_concurrency": 2,
    }.items():
        if not hasattr(cfg, k):
            setattr(cfg, k, v)
    bus = EventBus()
    build_plugins(cfg, bus)
    dispatcher = bus._plugins["outbound_dispatcher"]
    # dispatcher 已注册 wecom sender（构造顺序修复 + start 兜底双保险）
    assert "wecom" in dispatcher._channels
    assert "wecom:chat" in dispatcher._channels


def test_outbound_dropped_without_channel_logs_warning(tmp_path, caplog):
    """outbound 无渠道时不再静默丢弃，而是打 warning 留痕。"""
    import logging
    from vxbot.bus import EventEnvelope
    from vxbot.plugins.dispatcher import OutboundDispatcher

    bus = EventBus()
    dispatcher = OutboundDispatcher(bus)
    with caplog.at_level(logging.WARNING, logger="vxbot.plugins.dispatcher"):
        asyncio.run(dispatcher.handle(EventEnvelope(topic="outbound", payload="hi", target="wecom:u")))
    assert "outbound 无可用渠道" in caplog.text
