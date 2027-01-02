"""BusPlugin 注册与配置驱动动态加载验收。"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from vxbot.bus import BusPlugin, EventBus, EventEnvelope


class RecorderPlugin(BusPlugin):
    name = "recorder"
    topics = ("demo.topic",)
    core = True

    def __init__(self, bus, prefix="got:"):
        super().__init__(bus)
        self.prefix = prefix
        self.seen = []
        self.started = False
        self.stopped = False

    async def handle(self, envelope):
        self.seen.append(self.prefix + str(envelope.payload))

    async def start(self):
        self.started = True

    async def stop(self):
        self.stopped = True


def test_register_and_handle():
    async def scenario():
        bus = EventBus()
        plugin = RecorderPlugin(bus)
        bus.register(plugin)
        await bus.publish(EventEnvelope(topic="demo.topic", payload="hello"))
        await bus.drain()
        assert plugin.seen == ["got:hello"]

        bus.unregister("recorder")
        await bus.publish(EventEnvelope(topic="demo.topic", payload="after"))
        await bus.drain()
        assert plugin.seen == ["got:hello"]
        assert "recorder" not in bus._plugins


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

    asyncio.run(scenario())


def test_register_duplicate_fails():
    bus = EventBus()
    bus.register(RecorderPlugin(bus))
    with pytest.raises(ValueError, match="已注册"):
        bus.register(RecorderPlugin(bus))


def test_start_stop_lifecycle():
    async def scenario():
        bus = EventBus()
        plugin = RecorderPlugin(bus)
        bus.register(plugin)
        await bus.start_plugins()
        assert plugin.started
        await bus.stop_plugins()
        assert plugin.stopped

    asyncio.run(scenario())


def test_load_plugin_dynamic_import(monkeypatch):
    """配置驱动：module:Class 动态 import。"""
    mod = types.ModuleType("fake_plugins")
    mod.Rec = RecorderPlugin
    monkeypatch.setitem(sys.modules, "fake_plugins", mod)

    bus = EventBus()
    plugin = bus.load_plugin("fake_plugins:Rec", prefix="dyn:")
    assert isinstance(plugin, RecorderPlugin) and "recorder" in bus._plugins

    with pytest.raises(ValueError, match="格式错误"):
        bus.load_plugin("noseparator")

    mod.NotAPlugin = lambda bus: None
    monkeypatch.setitem(sys.modules, "fake_plugins", mod)
    with pytest.raises(TypeError, match="BusPlugin"):
        bus.load_plugin("fake_plugins:NotAPlugin")


def test_envelope_metadata():
    async def scenario():
        bus = EventBus()
        seen = []
        bus.on("x", lambda e: seen.append(e))
        env = EventEnvelope(
            topic="x",
            payload="p",
            source="wecom",
            target="wecom:chat1",
            reply_to="agent.result",
            correlation_id="c1",
            scope="bot:chat1",
        )
        await bus.publish(env)
        await bus.drain()
        assert seen[0].source == "wecom" and seen[0].reply_to == "agent.result"
        assert seen[0].scope == "bot:chat1" and seen[0].correlation_id == "c1"
        assert seen[0].event_id and seen[0].ts >= 0

    asyncio.run(scenario())


def test_start_plugins_isolates_failing_plugin():
    """单个插件 start() 抛异常不得阻断后续插件启动。"""

    class Boom(BusPlugin):
        name = "boom"
        topics = ()
        core = True

        async def start(self):
            raise RuntimeError("boom")

    async def scenario():
        bus = EventBus()
        bus.register(Boom(bus))
        plugin = RecorderPlugin(bus)
        bus.register(plugin)
        await bus.start_plugins()  # 不应抛出
        assert plugin.started
        await bus.stop_plugins()

    asyncio.run(scenario())
