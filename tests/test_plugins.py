"""总线插件验收（唯一形态 = gateway + codemode）：OutboundDispatcher 路由与 WeComBridge 出站 sender。"""

from __future__ import annotations

import asyncio

from vxbot.bus import EventBus
from vxbot.plugins import OutboundDispatcher


def test_outbound_dispatcher_routes_by_target(tmp_path):
    async def scenario():
        bus = EventBus()
        dispatcher = OutboundDispatcher(bus)
        bus.register(dispatcher)
        sent = []
        dispatcher.register_channel("wecom:chat1", lambda text: sent.append(text))

        from vxbot.bus import EventEnvelope

        await bus.publish(EventEnvelope(topic="outbound", payload="hello", target="wecom:chat1"))
        await bus.drain()
        assert sent == ["hello"]

        # 未知 target 静默忽略
        await bus.publish(EventEnvelope(topic="outbound", payload="x", target="nope"))
        await bus.drain()
        assert sent == ["hello"]

    asyncio.run(scenario())


def test_outbound_dispatcher_async_sender():
    async def scenario():
        bus = EventBus()
        dispatcher = OutboundDispatcher(bus)
        bus.register(dispatcher)
        sent = []

        async def sender(text):
            sent.append(text)

        dispatcher.register_channel("telegram:u1", sender)
        from vxbot.bus import EventEnvelope

        await bus.publish(EventEnvelope(topic="outbound", payload={"text": "hi"}, target="telegram:u1"))
        await bus.drain()
        assert sent == ["hi"]

    asyncio.run(scenario())
