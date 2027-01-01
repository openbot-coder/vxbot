"""Gateway 企微渠道桥测试：入站映射 / 出站发送 / fail-closed / 白名单 / 内核集成。"""

from __future__ import annotations

import asyncio

import pytest

from vxbot.bus.core import EventBus
from vxbot.gateway.channel_wecom import (
    TOPIC_IM_MESSAGE,
    TOPIC_OUTBOUND_NOTIFY,
    WeComChannel,
)
from vxbot.gateway.contract import GatewayEnvelope
from vxbot.gateway.jobrunner import TOPIC_GATEWAY_AUDIT
from vxbot.gateway.kernel import GatewayKernel

# ---------------------------------------------------------------- 工具


def _env(topic: str, payload: object) -> GatewayEnvelope:
    return GatewayEnvelope(topic=topic, payload=payload, source="test")


@pytest.fixture()
def _clean_registry():
    yield


class TestInboundMapping:
    def test_maps_legacy_envelope(self):
        ch = WeComChannel(EventBus())
        src = _env(TOPIC_IM_MESSAGE, {"text": "hi", "from": "u1"})
        out = asyncio.run(ch.handle(src))
        assert len(out) == 1
        mapped = out[0]
        assert mapped.topic == TOPIC_IM_MESSAGE
        assert mapped.payload == {"text": "hi", "from": "u1"}  # payload 透传
        assert mapped.event_kind == "im.message"
        assert mapped.meta.get("gateway") == "wecom"  # 网关视角标记
        assert mapped.trace_id == src.trace_id  # trace 沿用

    def test_preserves_routing_fields(self):
        ch = WeComChannel(EventBus())
        src = GatewayEnvelope(
            topic=TOPIC_IM_MESSAGE,
            payload={"text": "hi"},
            source="wecom",
            target="agent",
            reply_to="im.reply",
            auth={"user": "u1"},
            meta={"legacy": 1},
        )
        out = asyncio.run(ch.handle(src))
        assert out[0].target == "agent" and out[0].reply_to == "im.reply"
        assert out[0].auth == {"user": "u1"}
        assert out[0].meta["legacy"] == 1  # 原 meta 保留并叠加 gateway 标记

    def test_non_dict_payload_wraps_raw(self):
        ch = WeComChannel(EventBus())
        out = asyncio.run(ch.handle(_env(TOPIC_IM_MESSAGE, "raw-string")))
        assert out[0].payload == {"raw": "raw-string"}  # 非 dict 载荷兜底包装


class TestOutboundSend:
    def test_send_success_produces_audit(self):
        calls: list[tuple[str, str]] = []

        async def sender(text: str, target: str) -> str:
            calls.append((text, target))
            return "已发送到企微"

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t", "target": "c1"})))
        assert calls == [("t", "c1")]
        assert out[0].topic == TOPIC_GATEWAY_AUDIT
        assert out[0].payload["ok"] is True
        assert out[0].payload["channel"] == "wecom"
        assert out[0].source == "gateway.wecom"

    def test_send_failure_reported_in_audit(self):
        async def sender(text: str, target: str) -> str:
            return "企微发送失败"

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t", "target": "c1"})))
        assert out[0].payload["ok"] is False  # str 语义判负
        assert "c1" in out[0].payload["detail"]

    def test_bool_sender_result(self):
        async def sender(text: str, target: str) -> bool:
            return True

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t", "target": "c1"})))
        assert out[0].payload["ok"] is True  # bool 返回值直接采用

    def test_sender_exception_does_not_raise(self):
        async def sender(text: str, target: str) -> str:
            raise RuntimeError("api down")

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t", "target": "c1"})))
        assert out[0].payload["ok"] is False  # 异常归一为审计失败
        assert "RuntimeError" in out[0].payload["detail"]

    def test_empty_text_rejected(self):
        sent: list[str] = []

        async def sender(text: str, target: str) -> str:
            sent.append(text)
            return "已发送到企微"

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "", "target": "c1"})))
        assert sent == []  # 空文本不触达 sender
        assert out[0].payload["ok"] is False and "文本为空" in out[0].payload["detail"]

    def test_missing_target_rejected(self):
        sent: list[str] = []

        async def sender(text: str, target: str) -> str:
            sent.append(text)
            return "已发送到企微"

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t"})))
        assert sent == []  # 缺目标不触达 sender（对齐 #30：绝不静默不发）
        assert out[0].payload["ok"] is False and "缺少目标" in out[0].payload["detail"]

    def test_no_sender_fail_closed(self):
        ch = WeComChannel(EventBus())  # 未配置 sender
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "t", "target": "c1"})))
        assert out[0].payload["ok"] is False and "sender" in out[0].payload["detail"]

    def test_non_dict_payload_rejected(self):
        ch = WeComChannel(EventBus(), sender=None)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, ["not", "dict"])))
        assert out[0].payload["ok"] is False and "非 dict" in out[0].payload["detail"]

    def test_content_field_accepted(self):
        calls: list[str] = []

        async def sender(text: str, target: str) -> str:
            calls.append(text)
            return "已发送到企微"

        ch = WeComChannel(EventBus(), sender=sender)
        out = asyncio.run(ch.handle(_env(TOPIC_OUTBOUND_NOTIFY, {"content": "c", "chatid": "c9"})))
        assert calls == ["c"]  # content/chatid 字段别名同样支持
        assert out[0].payload["ok"] is True


class TestContract:
    def test_unknown_topic_returns_empty(self):
        ch = WeComChannel(EventBus())
        assert asyncio.run(ch.handle(_env("something.else", {}))) == []

    def test_whitelist_only_inbound_and_audit(self):
        ch = WeComChannel(EventBus())
        assert set(ch.allowed_publish) == {TOPIC_IM_MESSAGE, TOPIC_GATEWAY_AUDIT}

    def test_default_priority_eventsource(self):
        ch = WeComChannel(EventBus())
        assert ch.effective_priority() == 10

    def test_kernel_accepts_and_dispatches(self):
        """内核集成：notify → channel 发送 → audit 经白名单发布。"""
        collected: list[GatewayEnvelope] = []

        async def sender(text: str, target: str) -> str:
            return "已发送到企微"

        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.register(WeComChannel(bus, sender=sender))
        bus.on(TOPIC_GATEWAY_AUDIT, lambda env: collected.append(env))
        asyncio.run(kernel.start())

        async def drive():
            await bus.publish(_env(TOPIC_OUTBOUND_NOTIFY, {"text": "hi", "target": "c1"}))
            await bus.drain()

        asyncio.run(drive())
        assert len(collected) == 1 and collected[0].payload["ok"] is True
