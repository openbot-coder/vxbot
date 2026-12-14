"""阶段1 补充覆盖：backend/store 分支、cron 触发、WeComPlugin 包装、events 超时 flush。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vxbot.bus import EventBus, EventEnvelope, InProcessBackend
from vxbot.bus.events import EventStore
from vxbot.plugins.scheduler import SchedulerPlugin


def test_bus_with_custom_backend_and_store(tmp_path):
    async def scenario():
        class CaptureBackend:
            def __init__(self):
                self.published = []
                self.subs = {}

            async def publish(self, envelope):
                self.published.append(envelope)
                return True

            def subscribe(self, topic, handler):
                self.subs[topic] = handler

            def unsubscribe(self, topic, handler):
                self.subs.pop(topic, None)

            async def drain(self):
                pass

        backend = CaptureBackend()
        store = EventStore(tmp_path / "e.db")
        bus = EventBus(backend=backend)
        bus.register_store(store)
        await bus.start_store() if hasattr(bus, "start_store") else None
        try:
            await bus.publish(EventEnvelope(topic="im.message", payload={"msgid": "m", "text": "x"}, source="wecom"))
            assert len(backend.published) == 1
            assert store.query(topic="im.message")
            assert bus.store is store
        finally:
            store.close()

    asyncio.run(scenario())


def test_backend_subscribe_unsubscribe():
    backend = InProcessBackend()
    seen = []
    backend.subscribe("x", lambda e: seen.append(e))
    asyncio.run(backend.publish(EventEnvelope(topic="x", payload=1)))
    backend.unsubscribe("x", lambda e: seen.append(e))  # 不同引用，无操作
    asyncio.run(backend.drain())


def test_wecom_plugin_wraps_bridge(tmp_path):
    from vxbot.im.wecom.plugin import WeComPlugin

    cfg = SimpleNamespace(
        wecom_bot_id="bot",
        wecom_secret="sec",
        wecom_ws_url="wss://x",
        wecom_heartbeat=30,
        wecom_reconnect_delay=5,
        state_dir=tmp_path,
        wecom_bot_name="vxbot",
        wecom_allow_from="*",
    )
    bus = EventBus()
    plugin = WeComPlugin(bus, cfg)
    assert plugin.name == "wecom" and plugin.bridge is not None
    assert plugin.topics == ()


def test_cron_fires_outbound(tmp_path):
    """新版：定时触发 → notify 直接 outbound（用 interval 避免秒边界偶发）。"""

    async def scenario():
        from vxbot.plugins import OutboundDispatcher

        bus = EventBus()
        bus.register(OutboundDispatcher(bus))
        sent = []
        bus._plugins["outbound_dispatcher"].register_channel("wecom", lambda text, addr="": sent.append(text))

        script = tmp_path / "job.py"
        script.write_text("print('定时消息')", encoding="utf-8")
        scheduler = SchedulerPlugin(bus, tick=0.05, workdir=tmp_path)
        job, err = scheduler.create("interval", "c", str(script), {"seconds": 0.1}, mode="notify", target="wecom:chat1")
        assert err == "" and job is not None
        await scheduler.start()
        try:
            await asyncio.sleep(0.5)
            assert any("定时消息" in s for s in sent)
        finally:
            await scheduler.stop()

    asyncio.run(scenario())


def test_events_timeout_flush(tmp_path):
    async def scenario():
        store = EventStore(tmp_path / "e.db")
        await store.start()
        try:
            store.record(EventEnvelope(topic="task.completed", payload={"text": "状态"}))
            await asyncio.sleep(store.FLUSH_INTERVAL + 0.1)
            assert store.query(topic="task.completed")
        finally:
            await store.stop()
            store.close()

    asyncio.run(scenario())


def test_load_plugin_bad_spec_type():
    bus = EventBus()
    with pytest.raises(ValueError, match="格式错误"):
        bus.load_plugin("onlymodule")


def test_bus_error_emitter():
    bus = EventBus()
    seen = []
    bus.on("error", lambda exc: seen.append(exc))

    def boom(payload):
        raise RuntimeError("boom")

    bus.on("x", boom)
    bus.emit("x", 1)
    assert seen and isinstance(seen[0], RuntimeError)


def test_bus_async_handler_error_emitter():
    async def scenario():
        bus = EventBus()
        seen = []
        bus.on("error", lambda exc: seen.append(exc))

        async def boom(payload):
            raise RuntimeError("async boom")

        bus.on("y", boom)
        bus.emit("y", 1)
        await bus.drain()
        assert seen and isinstance(seen[0], RuntimeError)

    asyncio.run(scenario())
