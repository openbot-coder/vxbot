"""Scheduler 验收：cron 6 字段到秒、type+kwargs、mode/on_error、start/end、脚本执行与审计。"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime

from vxbot.bus import EventBus
from vxbot.plugins.scheduler import (
    ScheduleJob,
    SchedulerPlugin,
    cron_matches,
    new_job_id,
    validate_kwargs,
)


def make_plugin(bus=None, tmp_path=None, **kw):
    bus = bus or EventBus()
    plugin = SchedulerPlugin(bus, tick=0.01, workdir=tmp_path, **kw)
    return bus, plugin


def make_script(tmp_path, name="job.py", content="print('hello from script')"):
    p = tmp_path / name
    p.write_text(content, encoding="utf-8")
    return str(p)


# -- cron 6 字段 ----------------------------------------------------------
def test_cron_match_second_level():
    assert cron_matches("0 9 * * * *", datetime(2026, 1, 1, 9, 9, 0))
    assert cron_matches("30 9 * * * *", datetime(2026, 1, 1, 9, 9, 30))
    assert not cron_matches("0 9 * * * *", datetime(2026, 1, 1, 9, 9, 1))


def test_cron_match_step_and_lists():
    assert cron_matches("*/5 * * * * *", datetime(2026, 1, 1, 9, 0, 15))
    assert not cron_matches("*/5 * * * * *", datetime(2026, 1, 1, 9, 0, 16))
    assert cron_matches("0 9,10 * * * *", datetime(2026, 1, 1, 9, 10, 0))  # 分=10，在 9,10 列表


def test_cron_rejects_5_fields():
    assert not cron_matches("0 9 * * *", datetime(2026, 1, 1, 9, 0, 0))


def test_cron_day_or_week_semantics():
    # 日与周任一匹配即触发（标准 cron 语义）
    # 表达式 "0 0 9 * 2 *" = 秒0 分0 时9 日* 月2 周*，1月1日 09:00:00 月不匹配
    assert not cron_matches("0 0 9 * 2 *", datetime(2026, 1, 1, 9, 0, 0))
    assert cron_matches("0 0 9 * 1,2 *", datetime(2026, 2, 1, 9, 0, 0))  # 月=2 匹配


# -- 校验与 id ------------------------------------------------------------
def test_new_job_id_unique():
    assert len(new_job_id()) == 12 and new_job_id() != new_job_id()


def test_validate_kwargs():
    assert validate_kwargs("once", {"at": 123}) is None
    assert validate_kwargs("interval", {"seconds": 5}) is None
    assert validate_kwargs("cron", {"expr": "0 0 9 * * *"}) is None
    assert validate_kwargs("once", {"bad": 1}) is not None
    assert validate_kwargs("interval", {"seconds": -1}) is not None
    assert validate_kwargs("cron", {"expr": "0 9 * * *"}) is not None
    assert validate_kwargs("unknown", {}) is not None


# -- 创建 / 取消 ----------------------------------------------------------
def test_create_and_cancel(tmp_path):
    bus, plugin = make_plugin(tmp_path=tmp_path)
    script = make_script(tmp_path)
    job, err = plugin.create("once", "job1", script, {"at": time.time() + 3600}, target="wecom:u1")
    assert err == "" and job.id in plugin.jobs
    assert plugin.cancel(id=job.id)
    assert job.id not in plugin.jobs
    assert plugin.cancel(id="nope") is False


def test_create_rejects_duplicate_name(tmp_path):
    _, plugin = make_plugin(tmp_path=tmp_path)
    script = make_script(tmp_path)
    plugin.create("once", "same", script, {"at": time.time() + 3600})
    _, err = plugin.create("once", "same", script, {"at": time.time() + 3600})
    assert "已存在" in err


def test_create_rejects_bad_script_path(tmp_path):
    _, plugin = make_plugin(tmp_path=tmp_path)
    _, err = plugin.create("once", "x", "missing.py", {"at": time.time()})
    assert "无效" in err
    _, err2 = plugin.create("once", "y", "not_py.txt", {"at": time.time()})
    assert "无效" in err2


def test_create_rejects_window_and_mode(tmp_path):
    _, plugin = make_plugin(tmp_path=tmp_path)
    script = make_script(tmp_path)
    _, err = plugin.create("once", "a", script, {"at": 1}, end_time=time.time() - 1)
    assert "end_time" in err
    _, err2 = plugin.create("once", "b", script, {"at": 1}, mode="bad")
    assert "mode" in err2
    _, err3 = plugin.create("once", "c", script, {"at": 1}, on_error="bad")
    assert "on_error" in err3
    # kwargs 非法 → validate_kwargs 返回错误（194）
    _, err4 = plugin.create("once", "d", script, {"bad": 1})
    assert "once" in err4
    # end_time <= start_time（204）——两者都必须在未来，否则先被 end_time<=now 拦截
    now = time.time()
    _, err5 = plugin.create("once", "e", script, {"at": 1}, start_time=now + 200, end_time=now + 100)
    assert "start_time" in err5


def test_store_delete_and_disabled_skip(tmp_path):
    from vxbot.bus.events import EventStore

    async def scenario():
        store = EventStore(tmp_path / "e.db")
        bus, plugin = make_plugin(tmp_path=tmp_path, store=store)
        script = make_script(tmp_path)
        job, _ = plugin.create("once", "del", script, {"at": 1}, target="wecom:u")
        assert plugin.cancel(id=job.id)  # 触发 store.delete_job（232）
        assert store.load_jobs() == []
        # enabled=False 在 loop 里被跳过（282）
        job2, _ = plugin.create("interval", "dis", script, {"seconds": 1})
        job2.enabled = False
        await plugin.start()
        await asyncio.sleep(0.05)
        await plugin.stop()
        assert job2.run_count == 0
        store.close()

    asyncio.run(scenario())


# -- 执行 ----------------------------------------------------------------
def test_execute_notify_direct_send(tmp_path):
    async def scenario():
        from vxbot.plugins import OutboundDispatcher

        bus, plugin = make_plugin(tmp_path=tmp_path)
        bus.register(OutboundDispatcher(bus))
        dispatcher = bus._plugins["outbound_dispatcher"]
        sent = []
        dispatcher.register_channel("wecom", lambda text, addr="": sent.append((text, addr)))
        script = make_script(tmp_path, content="print('direct-notify')")
        job, err = plugin.create("once", "n", script, {"at": time.time() + 3600}, mode="notify", target="wecom:u1")
        assert err == ""
        await plugin.execute(job)
        await bus.drain()
        assert sent and "direct-notify" in sent[0][0] and sent[0][1] == "u1"

    asyncio.run(scenario())


def test_execute_empty_stdout_no_model(tmp_path):
    async def scenario():
        bus, plugin = make_plugin(tmp_path=tmp_path)
        seen = []
        bus.on("scheduled_job.prompt", lambda e: seen.append(e))
        script = make_script(tmp_path, content="pass")
        job, _ = plugin.create("once", "e", script, {"at": time.time()})
        await plugin.execute(job)
        await bus.drain()
        assert seen == []  # 空输出不调模型

    asyncio.run(scenario())


def test_execute_error_notify(tmp_path):
    async def scenario():
        bus, plugin = make_plugin(tmp_path=tmp_path)
        from vxbot.plugins import OutboundDispatcher

        bus.register(OutboundDispatcher(bus))
        dispatcher = bus._plugins["outbound_dispatcher"]
        sent = []
        dispatcher.register_channel("wecom", lambda text, addr="": sent.append(text))
        script = make_script(tmp_path, content="import sys; sys.exit(3)")
        job, _ = plugin.create("once", "f", script, {"at": time.time()}, on_error="notify", target="wecom:u1")
        await plugin.execute(job)
        await bus.drain()
        assert any("定时任务失败" in s for s in sent)

    asyncio.run(scenario())


def test_execute_audit_event(tmp_path):
    async def scenario():
        bus, plugin = make_plugin(tmp_path=tmp_path)
        audits = []
        bus.on("scheduled_job.executed", lambda e: audits.append(e))
        script = make_script(tmp_path, content="print('x')")
        job, _ = plugin.create("once", "a", script, {"at": time.time()})
        await plugin.execute(job)
        await bus.drain()
        assert audits and audits[0].payload["name"] == "a" and audits[0].payload["exit_code"] == 0

    asyncio.run(scenario())


# -- 生命周期 -------------------------------------------------------------
def test_load_jobs_roundtrip(tmp_path):
    from vxbot.bus.events import EventStore

    store = EventStore(tmp_path / "e.db")
    try:
        plugin = SchedulerPlugin(EventBus(), workdir=tmp_path, store=store)
        script = make_script(tmp_path)
        job, _ = plugin.create("once", "persist", script, {"at": 12345}, target="wecom:u1")
        # 模拟重启
        plugin2 = SchedulerPlugin(EventBus(), workdir=tmp_path, store=store)
        plugin2.load_jobs(store.load_jobs())
        assert job.id in plugin2.jobs
        restored = plugin2.jobs[job.id]
        assert restored.name == "persist" and restored.kwargs["at"] == 12345
        assert restored.target == "wecom:u1"
    finally:
        store.close()


def test_list_jobs(tmp_path):
    _, plugin = make_plugin(tmp_path=tmp_path)
    plugin.create("interval", "i", make_script(tmp_path), {"seconds": 60})
    jobs = plugin.list_jobs()
    assert jobs and jobs[0].kind == "interval" and jobs[0].name == "i"


def test_due_respects_window(tmp_path):
    _, plugin = make_plugin(tmp_path=tmp_path)
    job = ScheduleJob(id="x", name="x", kind="once", kwargs={"at": 100}, py_script_path="a.py")
    assert not plugin._due(job, 50)  # start 前（end None 不限）——实际 at 未到
    job.start_time = 200
    assert not plugin._due(job, 150)
    job.start_time = None
    job.end_time = 300
    assert not plugin._due(job, 400)


# -- 2026-12-16 生产回归：调度循环防死 / 重启恢复 / notify 路由 -------------
def test_loop_survives_execute_exception(tmp_path):
    """单任务 execute 抛异常不得杀死调度循环（原实现裸 await，炸一次全静默）。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path=tmp_path)

        async def boom(job):
            raise RuntimeError("boom")

        plugin.execute = boom
        await plugin.start()
        job, _ = plugin.create("once", "boom", make_script(tmp_path), {"at": time.time() - 1})
        for _ in range(50):
            await asyncio.sleep(0.01)
            if job.run_count >= 1:
                break
        assert job.run_count == 1  # 异常也被计次
        assert job.id not in plugin.jobs  # once 照常弹出
        assert not plugin._task.done()  # 循环还活着
        await plugin.stop()

    asyncio.run(scenario())


def test_loop_keeps_running_after_failed_job(tmp_path):
    """失败任务之后创建的新任务仍会被调度。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path=tmp_path)

        async def boom(job):
            raise RuntimeError("boom")

        plugin.execute = boom
        await plugin.start()
        j1, _ = plugin.create("once", "first", make_script(tmp_path), {"at": time.time() - 1})
        for _ in range(100):
            await asyncio.sleep(0.01)
            if j1.run_count >= 1:
                break
        j2, _ = plugin.create("once", "second", make_script(tmp_path), {"at": time.time() - 1})
        for _ in range(100):
            await asyncio.sleep(0.01)
            if j2.run_count >= 1:
                break
        assert j2.run_count == 1 and not plugin._task.done()
        await plugin.stop()

    asyncio.run(scenario())


def test_start_restores_jobs_and_drops_expired(tmp_path):
    """start() 自动从持久层恢复任务；有效期已过的丢弃并删除记录。"""
    from vxbot.bus.events import EventStore

    store = EventStore(tmp_path / "e.db")
    try:
        bus = EventBus()
        plugin = SchedulerPlugin(bus, workdir=tmp_path, store=store)
        script = make_script(tmp_path)
        job, _ = plugin.create("once", "future", script, {"at": time.time() + 3600})
        stale = ScheduleJob(
            id="expired1",
            name="old-window",
            kind="interval",
            kwargs={"seconds": 60},
            py_script_path=script,
            end_time=time.time() - 10,
        )
        store.save_job(stale.to_dict())

        # 模拟重启：全新实例、内存为空，只靠 store
        plugin2 = SchedulerPlugin(EventBus(), tick=0.01, workdir=tmp_path, store=EventStore(tmp_path / "e.db"))
        try:
            asyncio.run(plugin2.start())
            assert job.id in plugin2.jobs
            assert "expired1" not in plugin2.jobs
            assert [r["id"] for r in store.load_jobs()] == [job.id]
        finally:
            asyncio.run(plugin2.stop())
    finally:
        store.close()


def test_resolve_target_routes_session_scope(tmp_path):
    """会话 scope / 空目标 → wecom 可路由地址；已注册渠道原样保留。"""
    from vxbot.plugins.dispatcher import OutboundDispatcher
    from vxbot.plugins.scheduler import resolve_target

    bus = EventBus()
    disp = OutboundDispatcher(bus)
    disp.register_channel("wecom", lambda *a: None)
    disp.register_channel("email", lambda *a: None)
    bus.register(disp)

    assert resolve_target(bus, "") == "wecom"
    assert resolve_target(bus, "wecom") == "wecom"
    assert resolve_target(bus, "wecom:wrcGroup") == "wecom:wrcGroup"
    assert resolve_target(bus, "email:a@b.c") == "email:a@b.c"
    assert resolve_target(bus, "sess123:wrcGroup") == "wecom:wrcGroup"
    assert resolve_target(bus, "sess123:single:vex1023") == "wecom:vex1023"
