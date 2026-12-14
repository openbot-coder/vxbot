"""Telegram 渠道插件：Bot API 长轮询（primp HTTP）。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import primp

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from .base import InboundMessage

logger = logging.getLogger(__name__)


class TelegramPlugin(BusPlugin):
    """Telegram Bot API 长轮询插件（primp HTTP）。"""

    name = "telegram"
    topics = ()

    def __init__(
        self,
        bus: EventBus,
        token: str = "",
        poll_interval: float = 1.0,
        allowed_users: str = "",
        client: Any = None,
    ) -> None:
        super().__init__(bus)
        self.token = token
        self.poll_interval = poll_interval
        self.allowed = {u.strip() for u in allowed_users.split(",") if u.strip()}
        self.client = client or primp.Client(timeout=30)
        self._task: asyncio.Task[Any] | None = None
        self._offset = 0
        self._last_chat = ""
        self._register_sender()

    def _api(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def _register_sender(self) -> None:
        dispatcher = self.bus._plugins.get("outbound_dispatcher")
        if dispatcher is not None:
            dispatcher.register_channel("telegram", self.send_message)

    async def send_message(self, text: str, chat_id: str = "") -> str:
        target = chat_id or self._last_chat or ""
        if not target:
            return "错误：缺少 Telegram chat_id"
        response = await asyncio.to_thread(
            self.client.post,
            self._api("sendMessage"),
            json={"chat_id": target, "text": text},
        )
        return f"已发送（HTTP {response.status_code}）"

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _poll_loop(self) -> None:  # pragma: no cover - 真实长轮询循环
        while True:
            try:
                response = await asyncio.to_thread(
                    self.client.get,
                    self._api("getUpdates"),
                    params={"offset": self._offset, "timeout": 10},
                )
                data = response.json()
                for update in data.get("result", []):
                    self._offset = max(self._offset, update.get("update_id", 0) + 1)
                    await self._handle_update(update)
            except Exception as exc:  # pragma: no cover - 网络异常重试
                logger.warning(f"Telegram 轮询失败：{type(exc).__name__}: {exc}")
            await asyncio.sleep(self.poll_interval)

    async def _handle_update(self, update: dict[str, Any]) -> None:
        message = update.get("message") or {}
        chat = str(message.get("chat", {}).get("id", ""))
        user = str(message.get("from", {}).get("id", ""))
        text = str(message.get("text") or "")
        if not chat or not text:  # pragma: no cover - 非文本消息跳过
            return
        if self.allowed and user not in self.allowed:
            return
        self._last_chat = chat
        await self.bus.publish(
            EventEnvelope(
                topic=TOPIC_IM_MESSAGE,
                payload=InboundMessage(
                    chat=f"telegram:{chat}",
                    user=f"telegram:{user}",
                    text=text,
                    task=text,
                    msgid=f"tg-{update.get('update_id')}",
                ),
                source="telegram",
                scope=f"telegram:{chat}",
            )
        )
