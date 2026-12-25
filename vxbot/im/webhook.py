"""Webhook 渠道插件：HTTP POST 接收外部消息并转成 im.message。

安全默认（fail-closed）：默认仅绑定 127.0.0.1；未配置 token 时拒绝绑定非环回
地址（对外暴露必须显式配置 token 与 host）；鉴权使用 hmac.compare_digest 比较
（Webhook-Token / X-Webhook-Token 头优先，回落 body 的 token 字段）；请求体
默认上限 1MB，超限返回 413；stop 时关闭监听 socket 确保端口立即释放。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from .base import InboundMessage

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024  # 请求体上限 1MB，防止超大 Content-Length 耗尽内存


def _is_loopback_host(host: str) -> bool:
    """判断绑定地址是否为环回（127.0.0.0/8、::1、localhost）。"""
    host = (host or "").strip().lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class WebhookPlugin(BusPlugin):
    """Webhook 插件：HTTP POST 接收外部消息并转成 im.message。"""

    name = "webhook"
    topics = ()

    def __init__(
        self,
        bus: EventBus,
        port: int = 8080,
        path: str = "/webhook",
        token: str = "",
        host: str = "127.0.0.1",
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        super().__init__(bus)
        self.port, self.path, self.token = port, path, token
        self.host = host
        self.max_body_bytes = max_body_bytes
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        bus = self.bus
        path, token = self.path, self.token
        max_body = self.max_body_bytes

        if not token:
            if _is_loopback_host(self.host):
                logger.warning(
                    "webhook 未配置 token，仅绑定环回地址 %s（仅限本机调试；对外暴露必须显式配置 token 与 host）",
                    self.host,
                )
            else:
                raise RuntimeError(
                    f"webhook 未配置 token，拒绝绑定非环回地址 {self.host}："
                    "对外暴露必须显式配置 token，或将 host 设为 127.0.0.1 做本机调试"
                )

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                if self.path != path:
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                if length > max_body:
                    self.send_response(413)
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                    return
                body = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return
                if token:
                    # 头部优先（Webhook-Token / X-Webhook-Token），回落 body 的 token 字段；
                    # hmac.compare_digest 防时序侧信道，空 token 在启动阶段已 fail-closed
                    supplied = str(
                        self.headers.get("Webhook-Token")
                        or self.headers.get("X-Webhook-Token")
                        or data.get("token")
                        or ""
                    )
                    if not hmac.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                        self.send_response(401)
                        self.end_headers()
                        return
                text = str(data.get("text") or "")
                asyncio.run_coroutine_threadsafe(
                    bus.publish(
                        EventEnvelope(
                            topic=TOPIC_IM_MESSAGE,
                            payload=InboundMessage(
                                chat="webhook",
                                user=str(data.get("user") or "webhook"),
                                text=text,
                                task=text,
                                msgid=f"wh-{data.get('id') or id(data)}",
                            ),
                            source="webhook",
                            scope="webhook",
                        )
                    ),
                    loop,
                )
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    async def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()  # 关闭监听 socket，端口可立即重新绑定
            self._server = None
            self._thread = None
