"""Gateway 心跳源（issue #53 验收④）：周期向总线发布 gateway.tick。

此前仅定义了 TOPIC_GATEWAY_TICK 与 GatewayScheduler 监听，宿主进程无发布者，
生产链路不通；本模块提供可测试的最小心跳驱动，stop() 立即退出。
"""

from __future__ import annotations

import asyncio
from typing import Any

from vxbot.gateway.contract import GatewayEnvelope
from vxbot.gateway.jobrunner import TOPIC_GATEWAY_TICK


class GatewayHeartbeat:
    """周期性发布 gateway.tick 信封（内核级心跳，验收④）。"""

    def __init__(self, bus: Any, *, interval: float = 1.0) -> None:
        self.bus = bus
        self.interval = max(0.01, float(interval))
        self._stop = asyncio.Event()
        self.seq = 0

    def stop(self) -> None:
        """请求停止心跳循环。"""
        self._stop.set()

    async def run(self) -> None:
        """心跳主循环；stop() 或外部取消后立即退出。"""
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
                return
            except TimeoutError:
                pass
            self.seq += 1
            await self.bus.publish(
                GatewayEnvelope(
                    topic=TOPIC_GATEWAY_TICK,
                    payload={"seq": self.seq},
                    source="gateway",
                    event_kind="gateway.tick",
                )
            )
