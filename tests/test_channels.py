"""多渠道插件验收：Telegram/Email/Webhook 入站转 im.message、出站注册、参数校验。"""

from __future__ import annotations

import asyncio

from vxbot.bus import EventBus
from vxbot.im.email import EmailPlugin
from vxbot.im.telegram import TelegramPlugin
from vxbot.im.webhook import WebhookPlugin


class FakeResponse:
    status_code = 200

    def __init__(self, data=None):
        self._data = data or {"result": []}

    def json(self):
        return self._data


class FakeTelegramClient:
    def __init__(self, updates=None):
        self.updates = updates or []
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(("get", url, kwargs))
        return FakeResponse({"result": self.updates})

    def post(self, url, **kwargs):
        self.calls.append(("post", url, kwargs))
        return FakeResponse()


def test_telegram_inbound_and_outbound():
    async def scenario():
        bus = EventBus()
        from vxbot.plugins import OutboundDispatcher

        bus.register(OutboundDispatcher(bus))
        client = FakeTelegramClient(
            [
                {
                    "update_id": 1,
                    "message": {"chat": {"id": 123}, "from": {"id": 9}, "text": "帮我查天气"},
                }
            ]
        )
        plugin = TelegramPlugin(bus, token="t", client=client)
        bus.register(plugin)
        seen = []
        bus.on("im.message", lambda e: seen.append(e))
        await plugin._handle_update(client.updates[0])
        await bus.drain()
        assert seen and seen[0].payload.task == "帮我查天气"
        assert seen[0].source == "telegram"

        plugin._last_chat = "123"
        out = await plugin.send_message("结果")
        assert "HTTP 200" in out and client.calls[-1][0] == "post"

    asyncio.run(scenario())


def test_telegram_allowed_filter():
    async def scenario():
        bus = EventBus()
        plugin = TelegramPlugin(bus, token="t", allowed_users="9", client=FakeTelegramClient())
        seen = []
        bus.on("im.message", lambda e: seen.append(e))
        # 不允许的用户
        await plugin._handle_update(
            {
                "update_id": 2,
                "message": {
                    "chat": {"id": 1},
                    "from": {"id": 8},
                    "text": "x",
                },
            }
        )
        await bus.drain()
        assert seen == []

    asyncio.run(scenario())


def test_email_config_and_sender():
    bus = EventBus()
    from vxbot.plugins import OutboundDispatcher

    bus.register(OutboundDispatcher(bus))
    plugin = EmailPlugin(bus, imap_host="", smtp_host="", username="me@x.com", password="p")
    assert plugin.name == "email"
    # SMTP 未配置时返回错误文本
    out = asyncio.run(plugin.send_mail("hi"))
    assert "错误" in out


def test_webhook_config():
    bus = EventBus()
    plugin = WebhookPlugin(bus, port=9999, path="/hook", token="secret")
    assert plugin.name == "webhook" and plugin.port == 9999


def test_telegram_sender_no_chat():
    bus = EventBus()
    plugin = TelegramPlugin(bus, token="t", client=FakeTelegramClient())
    out = asyncio.run(plugin.send_message("hi"))
    assert "错误" in out
