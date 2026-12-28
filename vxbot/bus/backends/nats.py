"""NATS 事件后端：可选依赖 nats-py，延迟导入；可靠性语义由 NATS 负责。

- 只在连接时 import nats，核心路径不依赖它；
- 测试可注入 fake client（实现 publish/subscribe/drain）避免真实连接；
- P3 扩展：帧序列化完整保留 GatewayEnvelope 扩展字段（event_kind/auth/meta），
  使任一插件拆为独立进程后仍能通过内核 token scope 校验与事件分层落库；
  普通 EventEnvelope 帧向后兼容。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from ..core import EventEnvelope


def encode_envelope(envelope: EventEnvelope) -> dict[str, Any]:
    """事件信封 → NATS JSON 帧；GatewayEnvelope 扩展字段放 gateway 段。"""
    from vxbot.gateway.contract import GatewayEnvelope

    payload = (
        envelope.payload
        if isinstance(envelope.payload, (str, int, float, dict, list, type(None)))
        else str(envelope.payload)
    )
    data: dict[str, Any] = {
        "topic": envelope.topic,
        "payload": payload,
        "source": envelope.source,
        "target": envelope.target,
        "reply_to": envelope.reply_to,
        "correlation_id": envelope.correlation_id,
        "scope": envelope.scope,
        "event_id": envelope.event_id,
        "ts": envelope.ts,
    }
    if isinstance(envelope, GatewayEnvelope):
        data["gateway"] = {
            "event_kind": envelope.event_kind,
            "auth": envelope.auth,
            "meta": envelope.meta,
        }
    return data


def decode_envelope(data: dict[str, Any]) -> EventEnvelope:
    """NATS JSON 帧 → 事件信封；含 gateway 段还原 GatewayEnvelope。"""
    gw = data.get("gateway")
    if isinstance(gw, dict):
        from vxbot.gateway.contract import GatewayEnvelope

        return GatewayEnvelope(
            topic=data.get("topic", ""),
            payload=data.get("payload"),
            source=data.get("source", ""),
            target=data.get("target", ""),
            reply_to=data.get("reply_to", ""),
            correlation_id=data.get("correlation_id", ""),
            scope=data.get("scope", ""),
            event_id=data.get("event_id", ""),
            ts=data.get("ts", 0),
            event_kind=gw.get("event_kind", ""),
            auth=gw.get("auth"),
            meta=gw.get("meta") or {},
        )
    return EventEnvelope(
        topic=data.get("topic", ""),
        payload=data.get("payload"),
        source=data.get("source", ""),
        target=data.get("target", ""),
        reply_to=data.get("reply_to", ""),
        correlation_id=data.get("correlation_id", ""),
        scope=data.get("scope", ""),
        event_id=data.get("event_id", ""),
        ts=data.get("ts", 0),
    )


class NATSBackend:
    """NATS backend：把 EventEnvelope 序列化成 JSON 在 NATS topic 上收发。"""

    def __init__(self, url: str = "nats://127.0.0.1:4222", client: Any = None) -> None:
        self.url = url
        self._client = client
        self._subscriptions: list[Any] = []
        self._drained = False

    async def connect(self) -> None:
        if self._client is None:
            try:
                import nats
            except ImportError as exc:
                raise RuntimeError("nats-py 未安装，NATS 后端不可用（fail-closed）") from exc
            self._client = await nats.connect(self.url)  # pragma: no cover - 可选依赖

    async def publish(self, envelope: EventEnvelope) -> bool:
        await self.connect()
        payload = json.dumps(encode_envelope(envelope), ensure_ascii=False, default=str)
        await self._client.publish(envelope.topic, payload.encode("utf-8"))
        return True

    def subscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        # NATS 订阅是异步的：记录订阅意图，在 drain 前的 connect 阶段建立
        self._subscriptions.append((topic, handler))

    def unsubscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        for i, (t, h) in enumerate(self._subscriptions):
            if t == topic and h == handler:
                self._subscriptions.pop(i)
                break

    async def _setup_subscriptions(self) -> None:
        await self.connect()

        async def make_cb(handler):
            async def cb(msg):
                try:
                    data = json.loads(msg.data.decode("utf-8"))
                    env = decode_envelope(data)
                    result = handler(env)
                    if asyncio.iscoroutine(result):  # pragma: no cover - 异步 handler
                        await result  # pragma: no cover
                except Exception as exc:  # pragma: no cover - 解码/派发失败不中断 NATS 回调
                    logging.getLogger(__name__).warning("NATS 回调处理失败：%s: %s", type(exc).__name__, exc)

            return cb

        for topic, handler in list(self._subscriptions):
            sub = await self._client.subscribe(topic, cb=await make_cb(handler))
            setattr(self, "_nats_sub_" + str(id(handler)), sub)

    async def drain(self) -> None:
        if self._client is None or self._drained:
            return
        await self._setup_subscriptions()
        self._drained = True
        if hasattr(self._client, "drain"):
            await self._client.drain()


def attach_nats_bridge(bus: Any) -> None:
    """把 NATS 收到的信封注入 MessageBus._emitter（> 通配所有 topic）。

    桥接只做本地扇出、不再 backend.publish，因此不会产生 NATS 回环；
    远端插件通过 bus.on 注册的 handler（含内核监听器）由 emitter 触发。
    """
    backend = getattr(bus, "backend", None)
    emitter = getattr(bus, "_emitter", None)
    if isinstance(backend, NATSBackend) and emitter is not None:
        # 只分发到兼容层 handler，不再 backend.publish，避免 NATS 回环
        backend.subscribe(">", lambda env: emitter.emit(env.topic, env))
