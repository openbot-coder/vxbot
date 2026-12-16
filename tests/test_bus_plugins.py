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


# ---------------------------------------------------------------------------
# 2026-12-16 调度器静默失效 · 第四层根因回归
# WeComPlugin.start() 曾直接 await bridge.run()（长连接主循环，永不返回），
# bus.start_plugins() 按注册序逐个 await，卡死在 wecom——后续插件
# （task_runner/outbound/scheduler）永远得不到启动机会，调度器静默全灭。
# ---------------------------------------------------------------------------


class _GuardBridge:
    """假 bridge：run() 被调用即记录（真实 bridge.run 语义是永不返回）。"""

    def __init__(self) -> None:
        self.ran = False

    async def run(self) -> None:
        self.ran = True
        await asyncio.Event().wait()


def test_wecom_start_must_not_block_bus_start_plugins(tmp_path):
    """wecom.start() 不得驱动长连接；start_plugins 后调度器必须拿到启动机会。"""
    from types import SimpleNamespace

    from vxbot.im.wecom.plugin import WeComPlugin
    from vxbot.plugins.scheduler import SchedulerPlugin

    async def scenario():
        bus = EventBus()
        cfg = SimpleNamespace(
            wecom_bot_id="dummy-bot",
            wecom_secret="dummy-secret",
            wecom_reconnect_delay=5,
            wecom_heartbeat=30,
            wecom_ws_url="wss://example.invalid",
            state_dir=tmp_path,
        )
        wecom = WeComPlugin(bus, cfg)
        wecom.bridge = _GuardBridge()
        sched = SchedulerPlugin(bus, workdir=tmp_path, store=None, on_prompt=None)
        bus.register(wecom)
        bus.register(sched)

        await asyncio.wait_for(bus.start_plugins(), timeout=2.0)  # 修复前：此处超时

        assert not wecom.bridge.ran, "长连接应由 serve() 的 supervise 层驱动，而非 start()"
        assert sched._task is not None, "调度器未获得启动机会"
        await bus.stop_plugins()
        assert sched._task is None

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
