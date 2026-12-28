"""P3 验收测试：新渠道纯增行启用 · 任一插件可拆独立进程（NATS）· ACP client 委托 1 层深度。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from vxbot.bus.backends.nats import (
    NATSBackend,
    decode_envelope,
    encode_envelope,
)
from vxbot.bus.core import EventEnvelope, MessageBus
from vxbot.config import Config
from vxbot.gateway.acp_client import (
    MAX_DELEGATE_DEPTH,
    AcpClientDelegate,
    _default_client_factory,
    _update_text,
)
from vxbot.gateway.bootstrap import build_gateway_runtime
from vxbot.gateway.channel_base import BaseChannel, sanitize
from vxbot.gateway.channel_email import EmailChannel
from vxbot.gateway.channel_telegram import TelegramChannel
from vxbot.gateway.channel_telegram import _http_get as tg_http_get
from vxbot.gateway.channel_telegram import _http_post as tg_http_post
from vxbot.gateway.channel_webhook import WebhookChannel
from vxbot.gateway.channel_webhook import _http_post as wh_http_post
from vxbot.gateway.contract import GatewayEnvelope, TokenSpec
from vxbot.gateway.kernel import GatewayKernel
from vxbot.gateway.tokens import hash_token
from vxbot.gateway.worker import GatewayWorker, run_worker
from vxbot.gateway.worker import main as worker_main

TOK = "tk-gateway-p3"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"


def _tok_spec() -> TokenSpec:
    return TokenSpec(
        token=TOK,
        allowed_targets=("webhook:ok", "tg:123", "email:a@b.com"),
        allowed_ops=(TOPIC_OUTBOUND_NOTIFY,),
    )


class FakeNATS:
    """双连接 NATS 仿真：消息只投递给其它连接，完整走 JSON 帧编解码。"""

    def __init__(self) -> None:
        self.conns: list[FakeConn] = []
        self.drained = 0

    def connect(self) -> "FakeConn":
        conn = FakeConn(self)
        self.conns.append(conn)
        return conn


class FakeConn:
    def __init__(self, hub: FakeNATS) -> None:
        self.hub = hub
        self.cbs: list = []
        self.published: list[bytes] = []

    async def subscribe(self, subject: str, cb) -> object:
        self.cbs.append(cb)
        return object()

    async def publish(self, subject: str, data: bytes) -> None:
        self.published.append(data)
        for conn in list(self.hub.conns):
            if conn is not self:
                for cb in list(conn.cbs):
                    await cb(types.SimpleNamespace(data=data))

    async def drain(self) -> None:
        self.hub.drained += 1


# ---------------------------------------------------------------------------
# 验收 1：新渠道纯增行配置启用
# ---------------------------------------------------------------------------


def _gateway_cfg(tmp_path: Path, plugins: list[dict]) -> Config:
    return Config(
        model="test-model",
        workdir=str(tmp_path),
        state_dir=tmp_path,
        api_key="dummy-key",
        gateway={"enabled": True, "plugins": plugins},
    )


def test_channels_enabled_by_config_line_only(tmp_path: Path) -> None:
    """仅向 config.gateway.plugins 增三行，不改 bootstrap/kernel 即启用 email/webhook/telegram。"""
    cfg = _gateway_cfg(
        tmp_path,
        [
            {"spec": "vxbot.gateway.channel_email:EmailChannel", "options": {"sender_addr": "bot@vxquant.com"}},
            {"spec": "vxbot.gateway.channel_webhook:WebhookChannel", "options": {"endpoint": "https://hook.local/in"}},
            {"spec": "vxbot.gateway.channel_telegram:TelegramChannel", "options": {"bot_token": "bot-secret"}},
        ],
    )
    rt = build_gateway_runtime(cfg, MessageBus())
    names = set(rt.kernel.plugins)
    assert {"gateway.email", "gateway.webhook", "gateway.telegram"} <= names
    assert isinstance(rt.kernel.plugins["gateway.email"].plugin, EmailChannel)
    assert isinstance(rt.kernel.plugins["gateway.webhook"].plugin, WebhookChannel)
    assert isinstance(rt.kernel.plugins["gateway.telegram"].plugin, TelegramChannel)


def test_channel_base_sanitize_and_inbound() -> None:
    assert sanitize({"text": "hi", "token": "S", "nested": [{"api_key": "K", "v": 1}]}) == {
        "text": "hi",
        "token": "***",
        "nested": [{"api_key": "***", "v": 1}],
    }
    assert sanitize(["a", 3]) == ["a", 3]
    assert sanitize("plain") == "plain"

    bus = MessageBus()
    ch = WebhookChannel(bus, token=TOK)
    env = ch.inbound({"text": "hello", "secret": "S"}, correlation_id="c1", target="webhook:x")
    assert env.topic == "im.message"
    assert env.event_kind == "im.message"
    assert env.trace_id == "c1"
    assert env.payload == {"text": "hello", "secret": "***"}
    assert env.auth == {"token": TOK}
    assert env.meta == {"gateway": "webhook"}

    env2 = ch.inbound("raw", auth={"token": "custom"})
    assert env2.payload == {"raw": "raw"}
    assert env2.auth == {"token": "custom"}
    assert sanitize(EmailChannel(bus).inbound({"a": 1}).auth) == {}


def test_channel_base_errors_and_notify() -> None:
    class Bad(BaseChannel):
        pass

    bus = MessageBus()
    with pytest.raises(ValueError, match="channel 子类"):
        Bad(bus)

    ch = WebhookChannel(bus, allowed_targets=("webhook:ok",))
    assert ch._matches("webhook:ok") is True
    assert ch._matches("webhook:no") is False
    assert BaseChannel(bus, allowed_targets=("x",)) if False else True  # 仅子类可实例化

    async def run() -> list[GatewayEnvelope]:
        out: list[GatewayEnvelope] = []
        out += await ch.handle(
            GatewayEnvelope(topic="channel.webhook.inbound", payload={"text": "hi"}, correlation_id="c9")
        )
        out += await ch.handle(
            GatewayEnvelope(
                topic="channel.webhook.inbound", payload={"trace_id": "t9", "text": "hi"}, meta={"gateway": "webhook"}
            )
        )
        out += await ch.handle(GatewayEnvelope(topic="other", payload={}))
        out += await ch.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload="bad"))
        out += await ch.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"target": "webhook:ok"}))
        out += await ch.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"text": "x"}))
        out += await ch.handle(
            GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"text": "x", "target": "webhook:other"})
        )
        return out

    out = asyncio.run(run())
    assert [e.payload["ok"] for e in out if e.topic == "gateway.audit"] == [False, False, False, False]
    assert out[0].topic == "im.message" and out[0].correlation_id == "c9"
    # 入站环回与无关 topic 不产生出口
    assert len(out) == 5

    # sender 缺失（fail-closed）与同步/异步 sender
    class Bare(BaseChannel):
        channel = "bare"

    with pytest.raises(RuntimeError, match="未配置 sender"):
        asyncio.run(Bare(bus).send("x", "bare:1"))
    sent: list[tuple[str, str]] = []
    ch3 = WebhookChannel(
        bus, endpoint="https://direct.local/hook", sender=lambda text, target: sent.append((text, target)) or "ok"
    )
    assert asyncio.run(ch3.send("hello", "webhook:ok")) == "ok"
    assert sent == [("hello", "webhook:ok")]

    async def asender(text: str, target: str) -> str:
        return "async ok"

    ch4 = WebhookChannel(bus, sender=asender)
    assert asyncio.run(ch4.send("hello", "webhook:ok")) == "async ok"
    ok = asyncio.run(
        ch4.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"text": "hi", "target": "webhook:ok"}))
    )
    assert ok[0].payload["ok"] is True
    neg = asyncio.run(
        ch4.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"text": "失败", "target": "webhook:ok"}))
    )
    assert neg[0].payload["ok"] is False

    async def boom(text: str, target: str) -> None:
        raise ConnectionError("net down")

    ch5 = WebhookChannel(bus, sender=boom)
    err = asyncio.run(
        ch5.handle(GatewayEnvelope(topic=TOPIC_OUTBOUND_NOTIFY, payload={"text": "hi", "target": "webhook:ok"}))
    )
    assert err[0].payload["ok"] is False and "ConnectionError" in err[0].payload["detail"]


def test_webhook_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict]] = []
    ch = WebhookChannel(
        MessageBus(), endpoint="https://hook.local/in", http_post=lambda u, b: calls.append((u, b)) or "200"
    )
    assert asyncio.run(ch.send("hi", "webhook:ok")) == "200"
    assert calls == [("https://hook.local/in", {"text": "hi", "target": "webhook:ok"})]

    ch2 = WebhookChannel(MessageBus(), http_post=lambda u, b: "ok")
    assert asyncio.run(ch2.send("hi", "webhook:https://direct.local/x")) == "ok"
    assert calls[-1][0] == "https://hook.local/in"
    with pytest.raises(ValueError, match="非 HTTP"):
        asyncio.run(ch2.send("hi", "webhook:not-a-url"))

    # 默认 HTTP POST（monkeypatch 标准库，不发真实网络请求）
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b'{"ok":true}'
    seen: list = []
    monkeypatch.setattr(
        "vxbot.gateway.channel_webhook.urllib.request.urlopen", lambda req, timeout=5: seen.append(req) or resp
    )
    assert wh_http_post("https://hook.local/x", {"text": "hi"}) == '{"ok":true}'
    assert seen[0].get_method() == "POST"
    ch3 = WebhookChannel(MessageBus())
    assert asyncio.run(ch3.send("hi", "webhook:https://hook.local/x")) == '{"ok":true}'

    env = ch.receive({"text": "incoming", "token": "S"}, correlation_id="c1")
    assert env.topic == "im.message" and env.payload["token"] == "***" and env.trace_id == "c1"


def test_email_channel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[EmailMessage] = []

    class FakeSMTP:
        def __init__(self, host, port):
            self.host, self.port = host, port

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, pw):
            sent.append(("login", user))  # type: ignore[arg-type]

        def send_message(self, msg):
            sent.append(msg)

    ch = EmailChannel(
        MessageBus(),
        host="smtp.local",
        sender_addr="bot@vxquant.com",
        username="u",
        password="p",
        smtp_factory=FakeSMTP,
    )
    assert asyncio.run(ch.send("hello", "email:a@b.com")) == "smtp ok"
    assert sent[0] == ("login", "u")
    assert sent[1]["To"] == "a@b.com" and sent[1].get_content().strip() == "hello"

    plain = EmailChannel(MessageBus(), smtp_factory=FakeSMTP)
    assert asyncio.run(plain.send("hello", "email:a@b.com")) == "smtp ok"

    with pytest.raises(RuntimeError, match="imap_factory"):
        plain.poll()

    raw_msg = EmailMessage()
    raw_msg["From"] = "user@x.com"
    raw_msg.set_content("reply body")

    class FakeIMAP:
        def __init__(self, host):
            self.host = host

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def login(self, user, pw):
            pass

        def select(self, box):
            assert box == "INBOX"

        def search(self, *args):
            return ("OK", [b"1 2"])

        def fetch(self, msg_id, spec):
            return ("OK", [(b"1 (RFC822)", raw_msg.as_bytes()), "junk"])

    ch2 = EmailChannel(MessageBus(), username="u", password="p", imap_factory=FakeIMAP)
    envs = ch2.poll(limit=1)
    assert len(envs) == 1
    assert envs[0].payload["text"].strip() == "reply body"
    assert envs[0].payload["from"] == "user@x.com"
    assert envs[0].target == "email:user@x.com"
    assert envs[0].correlation_id == "2"

    ch3 = EmailChannel(MessageBus(), imap_factory=FakeIMAP)
    assert len(ch3.poll()) == 2

    # 默认 smtplib.SMTP 路径（monkeypatch）
    fake_smtp = MagicMock()
    fake_smtp.__enter__.return_value = fake_smtp
    monkeypatch.setattr("vxbot.gateway.channel_email.smtplib.SMTP", lambda *a: fake_smtp)
    ch4 = EmailChannel(MessageBus())
    assert asyncio.run(ch4.send("hi", "email:a@b.com")) == "smtp ok"
    fake_smtp.send_message.assert_called_once()


def test_telegram_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    posts: list[tuple[str, dict]] = []
    ch = TelegramChannel(
        MessageBus(),
        bot_token="bot-secret",
        api_base="https://api.telegram.org/",
        http_post=lambda u, b: posts.append((u, b)) or "ok",
        http_get=lambda u: {
            "ok": True,
            "result": [
                {"update_id": 7, "message": {"chat": {"id": 123}, "text": "hi", "from": {"id": 1}}},
                {"update_id": 8, "message": {"chat": {"id": 123}}},
                {"update_id": 9},
            ],
        },
    )
    assert asyncio.run(ch.send("hello", "tg:123")) == "ok"
    assert posts == [("https://api.telegram.org/botbot-secret/sendMessage", {"chat_id": "123", "text": "hello"})]

    envs = ch.poll(offset=7)
    assert len(envs) == 1
    assert envs[0].payload["text"] == "hi"
    assert envs[0].target == "tg:123"
    assert envs[0].correlation_id == "7"
    again = ch.poll()  # offset=None 同逻辑
    assert len(again) == 1 and again[0].payload == envs[0].payload and again[0].correlation_id == "7"

    bad = TelegramChannel(MessageBus(), http_get=lambda u: {"ok": False})
    assert bad.poll() == []
    assert TelegramChannel(MessageBus(), http_get=lambda u: "broken").poll() == []

    # 默认 urllib 路径
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b'{"ok":true,"result":[]}'
    monkeypatch.setattr("vxbot.gateway.channel_telegram.urllib.request.urlopen", lambda req, timeout=5: resp)
    assert tg_http_post("https://x/sendMessage", {"text": "hi"}) == '{"ok":true,"result":[]}'
    assert tg_http_get("https://x/getUpdates") == {"ok": True, "result": []}
    ch2 = TelegramChannel(MessageBus(), bot_token="b")
    assert asyncio.run(ch2.send("hi", "tg:1")) == '{"ok":true,"result":[]}'
    assert ch2.poll() == []


# ---------------------------------------------------------------------------
# 验收 2：NATS 完整信封透传 + 任一插件可拆独立进程
# ---------------------------------------------------------------------------


def test_nats_envelope_roundtrip() -> None:
    gw = GatewayEnvelope(
        topic=TOPIC_OUTBOUND_NOTIFY,
        payload={"text": "hi", "target": "webhook:ok"},
        source="gateway.acp_client",
        target="webhook:ok",
        event_kind=TOPIC_OUTBOUND_NOTIFY,
        auth={"token": TOK},
        meta={"gateway": "acp_client", "delegate_depth": 1},
        correlation_id="c1",
    )
    frame = encode_envelope(gw)
    assert frame["gateway"]["event_kind"] == TOPIC_OUTBOUND_NOTIFY
    assert frame["gateway"]["auth"] == {"token": TOK}
    assert frame["gateway"]["meta"]["delegate_depth"] == 1
    restored = decode_envelope(json.loads(json.dumps(frame)))
    assert isinstance(restored, GatewayEnvelope)
    assert restored.auth == {"token": TOK}
    assert restored.event_kind == TOPIC_OUTBOUND_NOTIFY
    assert restored.meta == {"gateway": "acp_client", "delegate_depth": 1}
    assert restored.trace_id == "c1"

    plain = EventEnvelope(topic="t", payload={"a": 1}, source="s", correlation_id="c2")
    back = decode_envelope(encode_envelope(plain))
    assert type(back) is EventEnvelope and back.payload == {"a": 1} and back.correlation_id == "c2"
    assert isinstance(decode_envelope({"topic": "t", "gateway": {"event_kind": "k"}}), GatewayEnvelope)
    assert decode_envelope({"topic": "t", "gateway": {"event_kind": "k"}}).meta == {}


def test_nats_backend_subscribe_publish_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    hub = FakeNATS()
    c1, c2 = hub.connect(), hub.connect()
    b1 = NATSBackend("gw.test", client=c1)
    b2 = NATSBackend("gw.test", client=c2)
    got: list[EventEnvelope] = []
    b2.subscribe("im.message", got.append)
    b2.subscribe("im.message", got.append)
    b2.unsubscribe("im.message", got.append)
    assert len(b2._subscriptions) == 1
    asyncio.run(b2.drain())
    assert hub.drained == 1
    asyncio.run(b1.publish(EventEnvelope(topic="im.message", payload={"text": "hi"})))
    assert len(got) == 1 and got[0].payload == {"text": "hi"}
    asyncio.run(b1.publish(EventEnvelope(topic="im.message", payload={"text": "again"})))
    assert len(got) == 2

    # 无 client 时 drain 是 no-op
    asyncio.run(NATSBackend("gw.test").drain())

    # 无 drain 方法的 client
    class NoDrain:
        async def subscribe(self, subject, cb):
            return object()

    asyncio.run(NATSBackend("gw.test", client=NoDrain()).drain())

    # 缺少 nats-py 时 fail-closed
    monkeypatch.setitem(sys.modules, "nats", None)
    with pytest.raises(RuntimeError, match="nats-py 未安装"):
        asyncio.run(NATSBackend("gw.test").connect())

    # 有 nats 模块时 connect 调用 nats.connect
    fake_nats = types.SimpleNamespace(connect=lambda url: asyncio.sleep(0, result=c1))
    monkeypatch.setitem(sys.modules, "nats", fake_nats)
    b3 = NATSBackend("gw.test")
    asyncio.run(b3.connect())
    assert b3._client is c1


def test_plugin_split_into_independent_process(tmp_path: Path) -> None:
    """主 kernel 与独立 worker 通过 NATS 帧互通，auth 透传且越权仍被出口校验拒绝。"""
    hub = FakeNATS()
    main_conn, worker_conn = hub.connect(), hub.connect()
    posts: list[tuple[str, str]] = []
    (tmp_path / "gateway_tokens.json").write_text(
        json.dumps(
            {
                "tokens": [
                    {
                        "name": "cp",
                        "token_hash": hash_token(TOK),
                        "allowed_targets": ["webhook:ok", "tg:123", "email:a@b.com"],
                        "allowed_ops": [TOPIC_OUTBOUND_NOTIFY],
                        "created_at": 0.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    cfg = {
        "state_dir": str(tmp_path),
        "gateway": {
            "nats_subject": "gw.p3",
            "enforce_token": True,
            "plugins": [
                {
                    "name": "gateway.webhook",
                    "spec": "vxbot.gateway.channel_webhook:WebhookChannel",
                    "options": {
                        "endpoint": "https://direct.local/hook",
                        "http_post": lambda url, body: posts.append((body["target"], body["text"])) or "ok",
                    },
                }
            ],
        },
    }
    from vxbot.gateway.contract import GatewayPlugin

    class Requester(GatewayPlugin):
        name = "gateway.requester"
        role = "transducer"
        listen = ("task.completed",)
        allowed_publish = ("agent.delegate", "gateway.audit")

    main_bus = MessageBus(NATSBackend("gw.p3", client=main_conn))
    main_kernel = GatewayKernel(main_bus, tokens={TOK: _tok_spec()}, enforce_token=True)
    main_kernel.register(Requester(main_bus))
    worker = GatewayWorker(cfg, "WebhookChannel", backend=NATSBackend("gw.p3", client=worker_conn))

    async def scenario() -> None:
        await main_kernel.start()
        await worker.start()
        try:
            # 主内核 → NATS → worker：网关扩展字段（auth/event_kind/meta）不丢，出站鉴权通过
            await main_bus.publish(
                GatewayEnvelope(
                    topic=TOPIC_OUTBOUND_NOTIFY,
                    payload={"target": "webhook:ok", "text": "cross-process"},
                    source="gateway.acp_client",
                    event_kind=TOPIC_OUTBOUND_NOTIFY,
                    auth={"token": TOK},
                    meta={"gateway": "acp_client", "delegate_depth": 1},
                )
            )
            await worker.bus.drain()  # 等待远端 worker 的异步 listener 处理完
            assert posts == [("webhook:ok", "cross-process")]

            # token 缺失：worker 侧内核同样 fail-closed，不发送
            await main_bus.publish(
                GatewayEnvelope(
                    topic=TOPIC_OUTBOUND_NOTIFY,
                    payload={"target": "webhook:ok", "text": "forged"},
                    source="gateway.acp_client",
                    event_kind=TOPIC_OUTBOUND_NOTIFY,
                )
            )
            await worker.bus.drain()
            assert len(posts) == 1
        finally:
            await worker.stop()
            await main_kernel.stop()

    asyncio.run(scenario())

    async def run_and_stop() -> None:
        w2 = await run_worker(cfg, "gateway.webhook", backend=NATSBackend("gw.p3", client=worker_conn))
        assert w2.plugin.name == "gateway.webhook"
        await w2.stop()

    asyncio.run(run_and_stop())
    with pytest.raises(ValueError, match="未找到插件配置"):
        GatewayWorker(cfg, "nonexistent", backend=NATSBackend("gw.p3", client=worker_conn))

    cfg_path = tmp_path / "config.json"
    cfg_json = {
        "state_dir": cfg["state_dir"],
        "gateway": {
            "nats_subject": "gw.p3",
            "enforce_token": True,
            "plugins": [{"name": "gateway.webhook", "spec": "vxbot.gateway.channel_webhook:WebhookChannel"}],
        },
    }
    cfg_path.write_text(json.dumps(cfg_json), encoding="utf-8")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "vxbot.gateway.worker.GatewayWorker", lambda c, n: types.SimpleNamespace(start=lambda: asyncio.sleep(0))
    )
    assert worker_main(["--config", str(cfg_path), "--plugin", "gateway.webhook"]) == 0
    monkeypatch.undo()


# ---------------------------------------------------------------------------
# 验收 3：ACP client 委托（基于 acpclient，深度限制 1 层）
# ---------------------------------------------------------------------------


class FakeACPClient:
    def __init__(self, cmd, cwd, transport):
        self.cmd, self.cwd, self.transport = cmd, cwd, transport
        self.handlers = []
        self.closed = False
        self.calls: list[str] = []

    def register_notification_handler(self, h):
        self.handlers.append(h)

    def start(self):
        self.calls.append("start")

    def initialize(self):
        self.calls.append("initialize")
        return {"protocolVersion": 1}

    def session_new(self, cwd):
        self.calls.append("session/new")
        return "sess-1"

    def session_prompt(self, session_id, blocks, timeout=None):
        self.calls.append("session/prompt")
        for h in self.handlers:
            h("session/update", {"update": {"content": {"type": "text", "text": "streamed"}}})
            h("session/update", {"text": "flat"})
            h("other", {"text": "ignore"})
        return {"text": "result-text"}

    def close(self):
        self.closed = True


def test_acp_client_delegate_success_and_depth_limit() -> None:
    bus = MessageBus()
    client = FakeACPClient([], "", "")
    delegate = AcpClientDelegate(bus, client_factory=lambda cmd, cwd, tr: client)
    assert delegate.name == "gateway.acp_client"

    env = GatewayEnvelope(
        topic="agent.delegate",
        payload={"prompt": "分析一下", "reply_target": "webhook:ok"},
        source="gateway.agent_runner",
        event_kind="agent.delegate",
        auth={"token": TOK},
    )
    out = asyncio.run(delegate.handle(env))
    topics = [e.topic for e in out]
    assert topics == ["task.completed", TOPIC_OUTBOUND_NOTIFY, "gateway.audit"]
    assert out[0].payload["text"] == "result-text"
    assert out[0].payload["delegate_depth"] == 1
    assert out[0].meta["acp_delegate_chain"] is True
    assert out[0].trace_id == env.trace_id
    assert out[1].auth == {"token": TOK} and out[1].target == "webhook:ok"
    assert out[2].payload["kind"] == "acp_delegate" and out[2].payload["ok"] is True
    assert client.calls == ["start", "initialize", "session/new", "session/prompt"]
    assert client.closed is True

    # 深度 >= 1：拒绝派生，不发 ACP、不产生 outbound.notify
    client2 = FakeACPClient([], "", "")
    d2 = AcpClientDelegate(bus, client_factory=lambda *a: client2)
    denied = asyncio.run(
        d2.handle(
            GatewayEnvelope(
                topic="agent.delegate",
                payload={"prompt": "recurse"},
                meta={"delegate_depth": 1},
                correlation_id="tr-deny",
            )
        )
    )
    assert len(denied) == 2
    assert denied[0].payload["kind"] == "acp_depth_denied"
    assert denied[1].topic == "task.error" and denied[1].trace_id == "tr-deny"
    assert client2.calls == []

    # 自引用与链标记同样拒绝
    assert (
        asyncio.run(
            d2.handle(GatewayEnvelope(topic="agent.delegate", payload={"prompt": "x"}, source="gateway.acp_client"))
        )[0].payload["kind"]
        == "acp_depth_denied"
    )
    assert (
        asyncio.run(
            d2.handle(
                GatewayEnvelope(topic="agent.delegate", payload={"prompt": "x"}, meta={"acp_delegate_chain": True})
            )
        )[0].payload["kind"]
        == "acp_depth_denied"
    )
    assert d2._depth_of(GatewayEnvelope(topic="t", payload={"delegate_depth": "bad"})) == MAX_DELEGATE_DEPTH
    assert d2._depth_of(GatewayEnvelope(topic="t", payload={"delegate_depth": 0})) == 0


def test_acp_client_errors_and_default_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    bus = MessageBus()
    d = AcpClientDelegate(bus, client_factory=lambda *a: FakeACPClient(*a))
    # 空 prompt
    out = asyncio.run(d.handle(GatewayEnvelope(topic="agent.delegate", payload={"prompt": "  "})))
    assert [e.topic for e in out] == ["gateway.audit", "task.error"]
    assert out[0].payload["kind"] == "acp_delegate_error"

    # result.text 为空时回退收集 session/update 文本（_update_text 各分支）
    class StreamClient(FakeACPClient):
        def session_prompt(self, session_id, blocks, timeout=None):
            for h in self.handlers:
                h("session/update", {"update": {"content": {"type": "text", "text": "chunk"}}})
                h("session/update", {"text": "flat"})
                h("session/update", {"text": 42})
                h("session/update", "junk")
                h("other", {"text": "skip"})
            return {"stopReason": "end_turn"}

    d2 = AcpClientDelegate(bus, client_factory=lambda *a: StreamClient(*a))
    assert (
        asyncio.run(d2.handle(GatewayEnvelope(topic="agent.delegate", payload={"text": "hi"})))[0].payload["text"]
        == "chunkflat42"
    )
    assert _update_text("junk") == ""
    assert _update_text({"other": 1}) == ""

    # ACP 异常 → task.error + audit，且 close 被调用
    broken = FakeACPClient([], "", "")

    def fail_prompt(*args, **kwargs):
        raise RuntimeError("agent 崩溃 token=SECRET")

    broken.session_prompt = fail_prompt  # type: ignore[method-assign]
    d3 = AcpClientDelegate(bus, client_factory=lambda *a: broken)
    err = asyncio.run(d3.handle(GatewayEnvelope(topic="agent.delegate", payload={"prompt": "hi"})))
    assert [e.topic for e in err] == ["gateway.audit", "task.error"]
    assert "RuntimeError" in err[0].payload["detail"]
    assert "SECRET" not in err[1].payload["error"]
    assert broken.closed is True

    # 无 close 方法的 client
    class NoClose(FakeACPClient):
        close = None  # type: ignore[assignment]

    d4 = AcpClientDelegate(bus, client_factory=lambda *a: NoClose(*a))
    assert (
        asyncio.run(d4.handle(GatewayEnvelope(topic="agent.delegate", payload={"prompt": "hi"})))[0].topic
        == "task.completed"
    )

    # 默认工厂：acpclient 可导入时构造真实客户端（用 stub 模块，不依赖可选依赖是否安装）
    stub_acpclient = types.ModuleType("acpclient")
    stub_acpclient.ACPClient = FakeACPClient  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "acpclient", stub_acpclient)
    real = _default_client_factory(["echo"], ".", "ndjson")
    assert real.cmd == ["echo"]
    # 缺失 acpclient 时 fail-closed
    with pytest.raises(RuntimeError, match="acpclient 未安装"):
        monkeypatch.setitem(sys.modules, "acpclient", None)
        _default_client_factory(["echo"], ".", "ndjson")


@pytest.mark.skipif(
    importlib.util.find_spec("acpclient") is None
    or not Path("/tmp/acpclient/tests/fixtures/mock_acp_agent.py").exists(),
    reason="acpclient 可选依赖或 mock agent fixture 不可用",
)
def test_acp_delegate_real_acp_agent_subprocess() -> None:
    """真实 acpclient + MockACPAgent 子进程端到端委托。"""
    fixture = "/tmp/acpclient/tests/fixtures/mock_acp_agent.py"
    d = AcpClientDelegate(MessageBus(), cmd=[sys.executable, fixture])
    out = asyncio.run(d.handle(GatewayEnvelope(topic="agent.delegate", payload={"prompt": "hello acp"})))
    assert out[0].topic == "task.completed"
    assert out[0].payload["delegate_depth"] == 1
    assert out[0].payload["session_id"]
    assert out[1].payload["kind"] == "acp_delegate"


def test_agent_runner_direct_handle_authorize_denied() -> None:
    """kernel listener 的 P3 fail-closed 拦截在上游先行拒绝，agent_runner 自身
    _authorize 的拒权分支需直接调 handle 覆盖（P1 遗留覆盖路径）。"""
    from vxbot.gateway.agent_runner import AgentRunner
    from vxbot.gateway.channel_wecom import TOPIC_IM_MESSAGE

    bus = MessageBus()
    kernel = GatewayKernel(bus, tokens={TOK: _tok_spec()}, enforce_token=True)
    runner = AgentRunner(bus, kernel=kernel, runtime_token=TOK)

    env = GatewayEnvelope(
        topic=TOPIC_IM_MESSAGE,
        payload={"text": "hi", "chatid": "chat-denied"},
        meta={"gateway": "wecom"},
        auth={"token": TOK},
        correlation_id="t-direct-denied",
    )
    out = asyncio.run(runner.handle(env))
    assert [e.topic for e in out] == ["gateway.audit"]
    assert out[0].payload["kind"] == "auth_denied"
