"""P3 Webhook 渠道：HTTP POST 出站 + HTTP 入站（纯增行配置启用）。"""

from __future__ import annotations

import asyncio
import json
import urllib.request
from typing import Any, Callable

from .channel_base import BaseChannel

Post = Callable[[str, dict[str, Any]], Any]


def _http_post(url: str, body: dict[str, Any]) -> str:
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - 目标由配置/白名单控制
        return resp.read().decode("utf-8", errors="replace")


class WebhookChannel(BaseChannel):
    """`config.gateway.plugins` 增一行 `spec=vxbot.gateway.channel_webhook:WebhookChannel` 即启用。"""

    channel = "webhook"
    target_prefix = "webhook:"

    def __init__(
        self,
        bus: Any,
        *,
        endpoint: str = "",
        http_post: Post | None = None,
        **options: Any,
    ) -> None:
        super().__init__(bus, **options)
        self.endpoint = endpoint
        self.http_post = http_post or _http_post

    async def send(self, text: str, target: str) -> Any:
        if self.sender is not None:
            return await super().send(text, target)
        url = self.endpoint or target.removeprefix(self.target_prefix)
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"webhook 目标非 HTTP URL：{url}")
        return await asyncio.to_thread(
            self.http_post, url, {"text": text, "target": target}
        )

    def receive(
        self,
        body: Any,
        *,
        target: str = "",
        reply_to: str = "",
        correlation_id: str = "",
        auth: dict[str, Any] | None = None,
    ):
        """HTTP 入站适配：返回可直接 publish 的 im.message 信封。"""
        return self.inbound(
            body,
            target=target,
            reply_to=reply_to,
            correlation_id=correlation_id,
            auth=auth,
        )
