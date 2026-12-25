"""OutboundDispatcher：订阅 outbound topic，按 target 路由到渠道插件。"""

from __future__ import annotations

import logging
from typing import Any

from ..bus import BusPlugin, EventBus, EventEnvelope

logger = logging.getLogger(__name__)


class OutboundDispatcher(BusPlugin):
    """出站插件：订阅 outbound topic，按 target 路由到渠道插件。"""

    name = "outbound_dispatcher"
    topics = ("outbound",)

    def __init__(self, bus: EventBus) -> None:
        super().__init__(bus)
        self._channels: dict[str, Any] = {}

    def register_channel(self, name: str, sender: Any) -> None:
        self._channels[name] = sender

    async def handle(self, envelope: EventEnvelope) -> None:
        target = envelope.target or ""
        sender = self._channels.get(target)
        address = ""
        if sender is None and ":" in target:
            prefix, address = target.split(":", 1)
            sender = self._channels.get(prefix)
        if sender is None:
            # 静默丢弃曾让「定时提醒没收到」极难排查，必须留痕
            logger.warning(f"outbound 无可用渠道，消息被丢弃：target={target!r}")
            return
        payload = envelope.payload
        if isinstance(payload, str):
            content = payload
        elif isinstance(payload, dict):
            content = str(payload.get("text", payload.get("content", payload)))
        else:
            content = str(getattr(payload, "text", payload))  # pragma: no cover - 其他载荷形态
        # 第二参数：地址（剥离渠道前缀），sender 用它定位具体会话/收件人
        result = sender(content, address) if address else sender(content)
        if hasattr(result, "__await__"):
            result = await result
        # 渠道 sender 的错误文案必须留痕：dispatcher 曾静默丢弃返回值，
        # 「定时提醒没收到」类问题在这里断线（issue #30）
        if isinstance(result, str) and result.startswith("错误"):
            logger.warning(f"outbound 渠道返回错误（target={target!r}）：{result}")
