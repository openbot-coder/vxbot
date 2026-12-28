"""GatewayHeartbeat 心跳驱动测试（issue #53 验收④）。"""

from __future__ import annotations

import asyncio

from vxbot.gateway.heartbeat import GatewayHeartbeat
from vxbot.gateway.jobrunner import TOPIC_GATEWAY_TICK


class RecordingBus:
    def __init__(self) -> None:
        self.published = []

    async def publish(self, env) -> None:
        self.published.append(env)


def test_heartbeat_publishes_ticks_and_stops():
    async def run():
        bus = RecordingBus()
        hb = GatewayHeartbeat(bus, interval=0.01)
        task = asyncio.create_task(hb.run())
        for _ in range(100):
            if hb.seq >= 2:
                break
            await asyncio.sleep(0.005)
        hb.stop()
        await asyncio.wait_for(task, timeout=1.0)
        assert hb.seq >= 2
        assert all(e.topic == TOPIC_GATEWAY_TICK for e in bus.published)
        assert all(e.event_kind == "gateway.tick" and e.source == "gateway" for e in bus.published)
        assert [e.payload["seq"] for e in bus.published] == list(range(1, hb.seq + 1))

    asyncio.run(run())


def test_heartbeat_stop_before_start_exits_immediately():
    async def run():
        bus = RecordingBus()
        hb = GatewayHeartbeat(bus, interval=0.01)
        hb.stop()
        await asyncio.wait_for(hb.run(), timeout=0.5)
        assert bus.published == []

    asyncio.run(run())
