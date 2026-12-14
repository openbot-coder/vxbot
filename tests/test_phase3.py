"""T25 验收：NATS backend 序列化/订阅、EventBus 热插拔 reload。"""

from __future__ import annotations

import asyncio
import json
import sys
import types

from vxbot.agent.nats_backend import NATSBackend
from vxbot.bus import BusPlugin, EventBus, EventEnvelope


class FakeNATSClient:
    def __init__(self):
        self.published = []
        self.subs = []
        self.drained = False

    async def publish(self, topic, payload):
        self.published.append((topic, payload))

    async def subscribe(self, topic, cb):
        sub = types.SimpleNamespace(topic=topic, cb=cb)
        self.subs.append(sub)
        return sub

    async def drain(self):
        self.drained = True


def test_nats_publish_serializes_envelope():
    async def scenario():
        client = FakeNATSClient()
        backend = NATSBackend("nats://fake", client=client)
        env = EventEnvelope(
            topic="im.message", payload={"msgid": "m", "text": "你好"}, source="wecom", scope="bot:chat1"
        )
        assert await backend.publish(env)
        topic, raw = client.published[0]
        assert topic == "im.message"
        data = json.loads(raw)
        assert data["source"] == "wecom" and data["scope"] == "bot:chat1"
        assert data["payload"]["text"] == "你好"

    asyncio.run(scenario())


def test_nats_subscribe_and_drain():
    async def scenario():
        client = FakeNATSClient()
        backend = NATSBackend(client=client)
        seen = []

        def handler(env):
            seen.append(env.payload)

        backend.subscribe("x", handler)
        backend.unsubscribe("x", handler)
        backend.subscribe("x", handler)
        await backend.drain()
        assert client.drained and len(client.subs) == 1
        # 模拟消息回调
        await client.subs[0].cb(types.SimpleNamespace(data=json.dumps({"topic": "x", "payload": "hi"}).encode()))
        assert seen == ["hi"]

    asyncio.run(scenario())


def test_bus_reload_plugin(monkeypatch):
    class P1(BusPlugin):
        name = "dynamic"
        topics = ("dyn.topic",)

        def __init__(self, bus, mark="old"):
            super().__init__(bus)
            self.mark = mark
            self.stopped = False

        async def handle(self, envelope):
            pass

        async def stop(self):
            self.stopped = True

    mod = types.ModuleType("dynmod")
    mod.P1 = P1
    monkeypatch.setitem(sys.modules, "dynmod", mod)

    async def scenario():
        bus = EventBus()
        old = bus.load_plugin("dynmod:P1", mark="old")
        assert old.stopped is False
        new = await bus.reload_plugin("dynmod:P1", plugin_name="dynamic", mark="new")
        assert isinstance(new, P1) and new.mark == "new"
        assert old.stopped
        assert bus._plugins["dynamic"] is new

    asyncio.run(scenario())


def test_nats_backend_without_client_drain():
    backend = NATSBackend()
    asyncio.run(backend.drain())
