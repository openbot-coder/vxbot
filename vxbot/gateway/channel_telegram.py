"""P3 Telegram 渠道：Bot API sendMessage 出站 + getUpdates 入站（纯增行配置启用）。"""

from __future__ import annotations

import asyncio
import json
import urllib.parse
import urllib.request
from typing import Any, Callable

from .channel_base import BaseChannel

Post = Callable[[str, dict[str, Any]], Any]
Get = Callable[[str], Any]


def _http_post(url: str, body: dict[str, Any]) -> str:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - 目标由配置控制
        return resp.read().decode("utf-8", errors="replace")


def _http_get(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310 - 目标由配置控制
        return json.loads(resp.read().decode("utf-8", errors="replace"))


class TelegramChannel(BaseChannel):
    """`config.gateway.plugins` 增一行 `spec=vxbot.gateway.channel_telegram:TelegramChannel` 即启用。"""

    channel = "telegram"
    target_prefix = "tg:"

    def __init__(
        self,
        bus: Any,
        *,
        api_base: str = "https://api.telegram.org",
        bot_token: str = "",
        http_post: Post | None = None,
        http_get: Get | None = None,
        **options: Any,
    ) -> None:
        super().__init__(bus, **options)
        self.api_base = api_base.rstrip("/")
        self.bot_token = bot_token
        self.http_post = http_post or _http_post
        self.http_get = http_get or _http_get

    async def send(self, text: str, target: str) -> Any:
        chat_id = target.removeprefix(self.target_prefix)
        url = f"{self.api_base}/bot{self.bot_token}/sendMessage"
        return await asyncio.to_thread(self.http_post, url, {"chat_id": chat_id, "text": text})

    def poll(self, *, offset: int | None = None) -> list[Any]:
        """单次 getUpdates 拉取并映射为 im.message 信封列表。"""
        params = {"timeout": 5}
        if offset is not None:
            params["offset"] = offset
        url = f"{self.api_base}/bot{self.bot_token}/getUpdates?{urllib.parse.urlencode(params)}"
        result = self.http_get(url)
        if not isinstance(result, dict) or not result.get("ok"):
            return []
        out: list[Any] = []
        for update in result.get("result", []):
            msg = update.get("message") or {}
            chat = msg.get("chat") or {}
            chat_id = chat.get("id")
            text = msg.get("text")
            if chat_id is None or not text:
                continue
            out.append(
                self.inbound(
                    {"text": text, "chat_id": chat_id, "from": msg.get("from", {})},
                    target=f"tg:{chat_id}",
                    correlation_id=str(update.get("update_id", "")),
                )
            )
        return out
