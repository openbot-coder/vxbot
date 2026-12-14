"""Webhook 渠道插件：HTTP POST 接收外部消息并转成 im.message。"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from .base import InboundMessage

logger = logging.getLogger(__name__)


class WebhookPlugin(BusPlugin):
    """Webhook 插件：HTTP POST 接收外部消息并转成 im.message。"""

    name = "webhook"
    topics = ()

    def __init__(self, bus: EventBus, port: int = 8080, path: str = "/webhook", token: str = "") -> None:
        super().__init__(bus)
        self.port, self.path, self.token = port, path, token
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    async def start(self) -> None:  # pragma: no cover - 真实 HTTP server
        loop = asyncio.get_running_loop()
        bus = self.bus
        path, token = self.path, self.token

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                if self.path != path:
                    self.send_response(404)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    data = json.loads(body)
                except json.JSONDecodeError:
                    self.send_response(400)
                    self.end_headers()
                    return
                if token and str(data.get("token") or "") != token:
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

        self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    async def stop(self) -> None:  # pragma: no cover - 真实 HTTP server
        if self._server is not None:
            self._server.shutdown()
            self._server = None
