"""补覆盖：pai 工具全局 scheduler fallback、scheduler 边界分支、cli on_prompt。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from scheduler_harness import SchedulerHarness

from tests._cm import tool_script_message
from vxbot.agent.pai import AgentDeps, build_agent
from vxbot.bus import EventBus
from vxbot.bus.events import EventStore
from vxbot.gateway.script_schedule import ScheduleJob, ScheduleJobRegistry, _bind_registry, _cron_field_matches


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
            # CodeMode 下工具都在 run_code 沙箱里（issue #67）
            return tool_script_message(name, args)
        return ModelResponse(parts=[TextPart(content="完成")])

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    asyncio.run(agent.run("任务", deps=deps))


def test_pai_global_scheduler_fallback(tmp_path):
    import vxbot.gateway.script_schedule as smod

    cfg = make_cfg(tmp_path)
    plugin = ScheduleJobRegistry(workdir=tmp_path)
    orig = smod._current_registry
    try:
        _bind_registry(plugin)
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
        smod._current_registry = orig


def test_pai_global_scheduler_absent(tmp_path):
    import vxbot.gateway.script_schedule as smod

    cfg = make_cfg(tmp_path)
    orig = smod._current_registry
    try:
        smod._current_registry = None
        run_tool("cancel_schedule", {"name": "x"}, cfg, AgentDeps(cfg=cfg))
        run_tool("list_schedules", {}, cfg, AgentDeps(cfg=cfg))
    finally:
        smod._current_registry = orig


def test_scheduler_edge_branches(tmp_path):
    assert _cron_field_matches("abc", 1, 59) is False  # 非数字字段
    assert _cron_field_matches("*/0", 1, 59) is False  # 步长 0

    from vxbot.gateway.script_schedule import validate_kwargs

    assert "无效" in str(validate_kwargs("cron", {"expr": "*/x * * * * *"}))

    store = EventStore(tmp_path / "e.db")
    plugin = ScheduleJobRegistry(workdir=tmp_path, store=store)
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
    once = ScheduleJob(id="o", name="o", kind="once", kwargs={"at": 100}, py_script_path="a.py")
    assert ScheduleJobRegistry.due(once, 150) is True
    interval = ScheduleJob(id="i", name="i", kind="interval", kwargs={"seconds": 10}, py_script_path="a.py", last_run=0)
    assert ScheduleJobRegistry.due(interval, 20) is True
    ScheduleJob(id="c", name="c", kind="cron", kwargs={"expr": "0 0 9 * * *"}, py_script_path="a.py")

    # cron due 分支
    cron_job = ScheduleJob(id="cd", name="cd", kind="cron", kwargs={"expr": "* * * * * *"}, py_script_path="a.py")
    assert ScheduleJobRegistry.due(cron_job, 100) is True

    # 未知类型
    unknown = ScheduleJob(id="u", name="u", kind="bad", kwargs={}, py_script_path="a.py")
    assert ScheduleJobRegistry.due(unknown, 100) is False


def test_scheduler_loop_removes_once(tmp_path):
    async def scenario():
        bus = EventBus()
        plugin = SchedulerHarness(bus, tmp_path, tick=0.01)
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

        def on_fired(envelope):
            p = envelope.payload if isinstance(envelope.payload, dict) else {}
            if p.get("prompt"):
                seen.append(p)

        bus.on("schedule.fired", on_fired)
        plugin = SchedulerHarness(bus, tmp_path)
        script = tmp_path / "job.py"
        script.write_text("print('data')", encoding="utf-8")
        job, _ = plugin.create("once", "p", str(script), {"at": 1}, mode="prompt")
        await plugin.execute(job)
        await bus.drain()
        assert seen and "data" in seen[0]["prompt"] and seen[0].get("job_id")

        plugin2 = SchedulerHarness(bus, tmp_path)
        job2, _ = plugin2.create("once", "p2", str(script), {"at": 1}, mode="prompt")
        await plugin2.execute(job2)
        await bus.drain()
        assert any(s.get("job_id") == job2.id for s in seen)

    asyncio.run(scenario())


def test_cli_scheduled_prompt_callback(tmp_path):
    """build_plugins 装配 gateway 脚本调度：prompt 模式产出 schedule.fired 交 AgentRunner。"""
    from vxbot.cli import build_plugins

    cfg = make_cfg(tmp_path)
    cfg.state_dir = tmp_path
    cfg.workdir = str(tmp_path)
    cfg.wecom_max_concurrency = 2
    cfg.wecom_task_timeout = 0
    bus = EventBus()
    build_plugins(cfg, bus)
    reg = bus.schedule_registry
    script = tmp_path / "job.py"
    script.write_text("print('x')", encoding="utf-8")
    job, _ = reg.create("once", "c", str(script), {"at": 1}, mode="prompt", target="wecom:u")

    async def scenario():
        fired = []
        bus.on("schedule.fired", lambda e: fired.append(e))
        runner = bus.gateway.kernel.plugins["gateway.script_jobrunner"].plugin  # type: ignore[index]
        for env in await runner.execute_job(job):
            await bus.publish(env)
        await bus.drain()
        assert any(
            isinstance(getattr(e, "payload", e), dict) and (getattr(e, "payload", e) or {}).get("prompt") for e in fired
        )

    asyncio.run(scenario())


def test_steer_mode_injects_target_session(tmp_path):
    """steer 模式：脚本执行后 schedule.fired 带 scope=target；prompt 用 scheduler:<id>。"""
    bus = EventBus()
    script = tmp_path / "job.py"
    script.write_text("print('data')", encoding="utf-8")
    plugin = SchedulerHarness(bus, tmp_path)
    job, err = plugin.create("once", "st", str(script), {"at": 1}, mode="steer", target="aib4Yx:single:u1")
    assert err == "" and job is not None
    fired = []

    async def run():
        bus.on("schedule.fired", lambda e: fired.append(e))
        await plugin.execute(job)

    asyncio.run(run())
    agent_fired = [e for e in fired if isinstance(e.payload, dict) and e.payload.get("prompt")]
    assert agent_fired and agent_fired[0].payload.get("mode") == "steer"
    assert agent_fired[0].payload.get("scope") == "aib4Yx:single:u1"

    plugin2 = SchedulerHarness(bus, tmp_path)
    pjob, _ = plugin2.create("once", "pr", str(script), {"at": 1}, mode="prompt", target="wecom:u")
    fired.clear()
    asyncio.run(plugin2.execute(pjob))
    agent_fired = [e for e in fired if isinstance(e.payload, dict) and e.payload.get("prompt")]
    assert agent_fired[0].payload.get("scope") == f"scheduler:{pjob.id}"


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


def test_script_jobrunner_handle_guards(tmp_path):
    from vxbot.gateway.contract import GatewayEnvelope
    from vxbot.gateway.script_schedule import TOPIC_SCHEDULE_FIRED, GatewayScriptJobRunner

    bus = EventBus()
    reg = ScheduleJobRegistry(workdir=tmp_path)
    runner = GatewayScriptJobRunner(bus, reg)

    async def run():
        assert await runner.handle(GatewayEnvelope(topic=TOPIC_SCHEDULE_FIRED, payload={}, source="t")) == []
        assert (
            await runner.handle(GatewayEnvelope(topic=TOPIC_SCHEDULE_FIRED, payload={"kind": "script_job"}, source="t"))
            == []
        )
        assert (
            await runner.handle(
                GatewayEnvelope(
                    topic=TOPIC_SCHEDULE_FIRED, payload={"kind": "script_job", "job": {"bad": 1}}, source="t"
                )
            )
            == []
        )

    asyncio.run(run())


def test_script_registry_restore_tolerates_bad_store(tmp_path):
    reg = ScheduleJobRegistry(
        workdir=tmp_path, store=SimpleNamespace(load_jobs=lambda: (_ for _ in ()).throw(RuntimeError("x")))
    )
    reg.restore_from_store()

    broken = ScheduleJobRegistry(
        workdir=tmp_path,
        store=SimpleNamespace(
            load_jobs=lambda: [{"id": "x", "kind": "once"}],
            delete_job=lambda _id: (_ for _ in ()).throw(RuntimeError("d")),
        ),
    )
    broken.restore_from_store()

    expired = ScheduleJobRegistry(
        workdir=tmp_path,
        store=SimpleNamespace(
            load_jobs=lambda: [
                {
                    "id": "e",
                    "name": "e",
                    "kind": "once",
                    "kwargs": {"at": 1},
                    "py_script_path": str(tmp_path / "job.py"),
                    "mode": "notify",
                    "on_error": "silent",
                    "remark": "",
                    "start_time": None,
                    "end_time": time.time() - 10,
                    "target": "",
                    "enabled": True,
                    "last_run": 0,
                    "run_count": 0,
                    "created_at": time.time(),
                }
            ],
            delete_job=lambda _id: (_ for _ in ()).throw(RuntimeError("d")),
        ),
    )
    (tmp_path / "job.py").write_text("print(1)", encoding="utf-8")
    expired.restore_from_store()


def test_script_persist_and_timeout(tmp_path):
    from vxbot.gateway.script_schedule import GatewayScriptJobRunner

    script = tmp_path / "slow.py"
    script.write_text("import time; time.sleep(2)", encoding="utf-8")
    bus = EventBus()
    es = EventStore(tmp_path / "e.db")
    reg = ScheduleJobRegistry(workdir=tmp_path, store=es)
    runner = GatewayScriptJobRunner(bus, reg, script_timeout=0.05)
    job, _ = reg.create("once", "t", str(script), {"at": 1})

    def _boom_save(_d):
        raise RuntimeError("s")

    es.save_job = _boom_save  # type: ignore[method-assign]

    async def run():
        code, _, err = await runner.run_script(job)
        assert code == -1 and "超时" in err
        runner._persist_job(job)

    asyncio.run(run())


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
