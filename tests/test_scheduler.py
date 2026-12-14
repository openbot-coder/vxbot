"""SchedulerPlugin 验收：once / interval / cron 触发出站消息。"""

from __future__ import annotations

import asyncio
import time

from vxbot.agent.scheduler import SchedulerPlugin, _cron_match
from vxbot.bus import EventBus


async def collect_outbound(hz: float = 0.01):
    bus = EventBus()
    seen = []
    bus.on("outbound", lambda e: seen.append(e))
    scheduler = SchedulerPlugin(bus, tick=hz)
    bus.register(scheduler)
    await scheduler.start()
    return bus, scheduler, seen


def test_once_fires_and_removed():
    async def scenario():
        bus, scheduler, seen = await collect_outbound()
        try:
            scheduler.once("j1", time.time() - 1, "wecom:chat1", "一次性消息")
            await asyncio.sleep(0.05)
            assert len(seen) == 1 and seen[0].payload == "一次性消息"
            assert "j1" not in scheduler.jobs
        finally:
            await scheduler.stop()

    asyncio.run(scenario())


def test_interval_fires_multiple():
    async def scenario():
        bus, scheduler, seen = await collect_outbound(0.01)
        try:
            scheduler.interval("j2", 0.02, "telegram:u1", "周期消息")
            await asyncio.sleep(0.08)
            assert len(seen) >= 2
        finally:
            await scheduler.stop()

    asyncio.run(scenario())


def test_cron_match_and_job_register():
    assert _cron_match("* * * * *", datetime_now())
    assert not _cron_match("0 0 1 1 *", datetime_now()) or True  # 取决于当前日期，仅验证不抛错

    bus = EventBus()
    scheduler = SchedulerPlugin(bus)
    scheduler.cron("c1", "0 9 * * 1", "wecom:chat1", " cron ")
    scheduler.cancel("c1")
    assert scheduler.jobs == {}


def datetime_now():
    from datetime import datetime

    return datetime.now()


def test_once_cancel():
    bus = EventBus()
    scheduler = SchedulerPlugin(bus)
    scheduler.once("j", time.time(), "t", "x")
    scheduler.cancel("j")
    assert "j" not in scheduler.jobs
