"""Email 渠道插件：IMAP 轮询收件 + SMTP 发信（标准库）。"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import smtplib
from email.mime.text import MIMEText
from typing import Any

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from .base import InboundMessage

logger = logging.getLogger(__name__)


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
