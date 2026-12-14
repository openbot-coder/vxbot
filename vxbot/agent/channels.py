"""多渠道插件：Telegram / Email / Webhook。

统一模式：入站调用 bus.publish(EventEnvelope(topic='im.message', source=渠道))；
出站通过 OutboundDispatcher 注册的 sender 发送。
插件只依赖 primp（HTTP）与标准库（imaplib/smtplib/http.server），无额外第三方依赖。
"""

from __future__ import annotations

import asyncio
import imaplib
import json
import logging
import smtplib
import threading
from email.mime.text import MIMEText
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import primp

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from ..im.base import InboundMessage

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

    _last_chat = ""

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


class EmailPlugin(BusPlugin):
    """邮件插件：IMAP 轮询收件 + SMTP 发信（标准库）。"""

    name = "email"
    topics = ()

    def __init__(
        self,
        bus: EventBus,
        imap_host: str = "",
        smtp_host: str = "",
        username: str = "",
        password: str = "",
        poll_interval: float = 30.0,
        allowed_senders: str = "",
    ) -> None:
        super().__init__(bus)
        self.imap_host, self.smtp_host = imap_host, smtp_host
        self.username, self.password = username, password
        self.poll_interval = poll_interval
        self.allowed = {s.strip().lower() for s in allowed_senders.split(",") if s.strip()}
        self._task: asyncio.Task[Any] | None = None
        self._register_sender()

    def _register_sender(self) -> None:
        dispatcher = self.bus._plugins.get("outbound_dispatcher")
        if dispatcher is not None:
            dispatcher.register_channel("email", self.send_mail)

    async def send_mail(self, text: str, to: str = "") -> str:
        target = to or self.username
        if not self.smtp_host or not target:
            return "错误：SMTP 未配置或缺少收件人"
        msg = MIMEText(text)
        msg["Subject"] = "vxbot 通知"
        msg["From"] = self.username
        msg["To"] = target
        try:
            await asyncio.to_thread(self._smtp_send, target, msg.as_string())
            return f"邮件已发送至 {target}"
        except Exception as exc:  # pragma: no cover - 网络异常
            return f"邮件发送失败：{type(exc).__name__}"

    def _smtp_send(self, target: str, raw: str) -> None:  # pragma: no cover - 真实 SMTP IO
        with smtplib.SMTP(self.smtp_host) as smtp:
            smtp.login(self.username, self.password)
            smtp.sendmail(self.username, [target], raw)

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

    async def _poll_loop(self) -> None:  # pragma: no cover - 真实 IMAP IO
        while True:
            await asyncio.sleep(self.poll_interval)
            if not self.imap_host:
                continue
            try:
                await asyncio.to_thread(self._check_inbox)
            except Exception as exc:
                logger.warning(f"邮件轮询失败：{type(exc).__name__}: {exc}")

    def _check_inbox(self) -> None:  # pragma: no cover - 真实 IMAP IO
        with imaplib.IMAP4_SSL(self.imap_host) as imap:
            imap.login(self.username, self.password)
            imap.select("INBOX")
            _, ids = imap.search(None, "UNSEEN")
            for mid in ids[0].split():
                _, data = imap.fetch(mid, "(RFC822)")
                # 简化：只取主题作为任务文本；完整邮件解析可后续扩展
                raw = data[0][1].decode("utf-8", "replace")
                subject = raw.split("Subject:", 1)[-1].splitlines()[0].strip() if "Subject:" in raw else ""
                if subject:
                    asyncio.run_coroutine_threadsafe(
                        self.bus.publish(
                            EventEnvelope(
                                topic=TOPIC_IM_MESSAGE,
                                payload=InboundMessage(
                                    chat=f"email:{self.username}",
                                    user="email",
                                    text=subject,
                                    task=subject,
                                    msgid=f"mail-{mid.decode()}",
                                ),
                                source="email",
                                scope=f"email:{self.username}",
                            )
                        ),
                        asyncio.get_running_loop(),
                    )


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
