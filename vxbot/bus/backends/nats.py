"""NATS 事件后端：可选依赖 nats-py，延迟导入；可靠性语义由 NATS 负责。

- 只在实例化时 import nats，核心路径不依赖它；
- 测试可注入 fake client（实现 publish/subscribe/drain）避免真实连接。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from ..core import EventEnvelope


class NATSBackend:
    """NATS backend：把 EventEnvelope 序列化成 JSON 在 NATS topic 上收发。"""

    def __init__(self, url: str = "nats://127.0.0.1:4222", client: Any = None) -> None:
        self.url = url
        self._client = client
        self._subscriptions: list[Any] = []

    async def connect(self) -> None:
        if self._client is None:
            import nats  # pragma: no cover - 可选依赖，延迟导入

            self._client = await nats.connect(self.url)  # pragma: no cover

    async def publish(self, envelope: EventEnvelope) -> bool:
        await self.connect()
        payload = json.dumps(
            {
                "topic": envelope.topic,
                "payload": envelope.payload
                if isinstance(envelope.payload, (str, int, float, dict, list, type(None)))
                else str(envelope.payload),
                "source": envelope.source,
                "target": envelope.target,
                "reply_to": envelope.reply_to,
                "correlation_id": envelope.correlation_id,
                "scope": envelope.scope,
                "event_id": envelope.event_id,
                "ts": envelope.ts,
            },
            ensure_ascii=False,
            default=str,
        )
        await self._client.publish(envelope.topic, payload.encode("utf-8"))
        return True

    def subscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        # NATS 订阅是异步的：记录订阅意图，在 drain 前的 connect 阶段建立
        self._subscriptions.append((topic, handler))

    def unsubscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        self._subscriptions = [(t, h) for t, h in self._subscriptions if not (t == topic and h == handler)]

    async def _setup_subscriptions(self) -> None:
        await self.connect()

        async def make_cb(handler):
            async def cb(msg):
                try:
                    data = json.loads(msg.data.decode("utf-8"))
                    env = EventEnvelope(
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
                    result = handler(env)
                    if asyncio.iscoroutine(result):  # pragma: no cover - 异步 handler
                        await result  # pragma: no cover
                except Exception:  # pragma: no cover - 解码失败跳过
                    pass

            return cb

        for topic, handler in list(self._subscriptions):
            sub = await self._client.subscribe(topic, cb=await make_cb(handler))
            setattr(self, "_nats_sub_" + str(id(handler)), sub)

    async def drain(self) -> None:
        if self._client is None:
            return
        await self._setup_subscriptions()
        if hasattr(self._client, "drain"):
            await self._client.drain()
