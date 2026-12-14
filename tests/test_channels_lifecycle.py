"""渠道插件生命周期与发送分支补充覆盖。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from vxbot.bus import EventBus
from vxbot.im.email import EmailPlugin
from vxbot.im.telegram import TelegramPlugin


def test_telegram_start_stop(tmp_path):
    async def scenario():
        bus = EventBus()

        class FakeClient:
            def get(self, *a, **kw):
                return SimpleNamespace(json=lambda: {"result": []}, status_code=200)

        plugin = TelegramPlugin(bus, token="t", client=FakeClient(), poll_interval=0.01)
        await plugin.start()
        assert plugin._task is not None
        await asyncio.sleep(0.02)
        await plugin.stop()
        assert plugin._task is None
        # 再次 stop 无操作
        await plugin.stop()

    asyncio.run(scenario())


def test_email_start_stop():
    async def scenario():
        bus = EventBus()
        plugin = EmailPlugin(bus, imap_host="", smtp_host="", username="a@b.com", password="p", poll_interval=0.01)
        await plugin.start()
        assert plugin._task is not None
        await asyncio.sleep(0.02)
        await plugin.stop()
        assert plugin._task is None
        await plugin.stop()

    asyncio.run(scenario())


def test_email_send_configured(monkeypatch):
    async def scenario():
        bus = EventBus()
        plugin = EmailPlugin(bus, imap_host="", smtp_host="smtp.x.com", username="a@b.com", password="p")
        calls = []

        def fake_send(target, raw):
            calls.append((target, raw))

        monkeypatch.setattr(plugin, "_smtp_send", fake_send)
        out = await plugin.send_mail("你好", "to@x.com")
        assert "已发送" in out and calls[0][0] == "to@x.com"

    asyncio.run(scenario())


def test_telegram_handle_update_skips_empty():
    async def scenario():
        bus = EventBus()
        from vxbot.im.telegram import TelegramPlugin

        class C:
            def post(self, *a, **kw):
                pass

        plugin = TelegramPlugin(bus, token="t", client=C())
        seen = []
        bus.on("im.message", lambda e: seen.append(e))
        await plugin._handle_update({"update_id": 1, "message": {"chat": {"id": 1}, "text": ""}})
        await bus.drain()
        assert seen == []

    asyncio.run(scenario())
