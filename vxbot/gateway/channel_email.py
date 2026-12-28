"""P3 Email 渠道：SMTP 出站 + IMAP 入站轮询（纯增行配置启用）。"""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any, Callable

from .channel_base import BaseChannel

SmtpFactory = Callable[..., Any]
ImapFactory = Callable[..., Any]


class EmailChannel(BaseChannel):
    """`config.gateway.plugins` 增一行 `spec=vxbot.gateway.channel_email:EmailChannel` 即启用。"""

    channel = "email"
    target_prefix = "email:"

    def __init__(
        self,
        bus: Any,
        *,
        host: str = "",
        port: int = 25,
        sender_addr: str = "",
        username: str = "",
        password: str = "",
        smtp_factory: SmtpFactory | None = None,
        imap_factory: ImapFactory | None = None,
        **options: Any,
    ) -> None:
        super().__init__(bus, **options)
        self.host = host
        self.port = port
        self.sender_addr = sender_addr
        self.username = username
        self.password = password
        self.smtp_factory = smtp_factory or smtplib.SMTP
        self.imap_factory = imap_factory

    def _smtp_send(self, text: str, target: str) -> str:
        msg = EmailMessage()
        msg["From"] = self.sender_addr
        msg["To"] = target.removeprefix(self.target_prefix)
        msg["Subject"] = "[gateway]"
        msg.set_content(text)
        with self.smtp_factory(self.host, self.port) as smtp:
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)
        return "smtp ok"

    async def send(self, text: str, target: str) -> str:
        return await asyncio.to_thread(self._smtp_send, text, target)

    def poll(self, *, limit: int = 10) -> list[Any]:
        """单次 IMAP INBOX 拉取（无守护循环，便于由调度器/外部驱动）。"""
        if self.imap_factory is None:
            raise RuntimeError("email: 未配置 imap_factory，入站轮询不可用")
        with self.imap_factory(self.host) as imap:
            if self.username:
                imap.login(self.username, self.password)
            imap.select("INBOX")
            _, data = imap.search(None, "UNSEEN")
            ids = (data[0].split() if data else [])[-limit:]
            out: list[Any] = []
            for msg_id in ids:
                _, raw = imap.fetch(msg_id, "(RFC822)")
                text = ""
                sender = ""
                message_id = msg_id.decode("ascii", errors="replace")
                for part in raw or []:
                    if isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], bytes):
                        from email import policy
                        from email.parser import BytesParser

                        email_msg = BytesParser(policy=policy.default).parsebytes(part[1])
                        text = email_msg.get_body(preferencelist=("plain",)) or email_msg
                        text = str(text.get_content())
                        sender = str(email_msg.get("From", ""))
                out.append(
                    self.inbound(
                        {"text": text, "from": sender},
                        target=f"email:{sender}" if sender else "",
                        correlation_id=message_id,
                    )
                )
            return out
