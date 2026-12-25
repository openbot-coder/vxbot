"""Email 渠道插件：IMAP 轮询收件 + SMTP 发信（标准库）。

入站安全（issue #29）：`allowed_senders` 白名单生效——发件人地址大小写归一化后
比对，未命中/空发件人/畸形 From 一律拒绝（仅记脱敏审计日志，不发布消息、不触发
Agent）；白名单为空时默认拒绝全部入站任务（禁止「空即全放行」）。任务文本取邮件
正文，Subject 仅作元数据前缀，避免把标题误当指令执行。
"""

from __future__ import annotations

import asyncio
import email.policy
import imaplib
import logging
import smtplib
from email import message_from_bytes
from email.mime.text import MIMEText
from email.utils import parseaddr
from typing import Any

from ..bus import TOPIC_IM_MESSAGE, BusPlugin, EventBus, EventEnvelope
from .base import InboundMessage

logger = logging.getLogger(__name__)


def _iter_text_parts(msg: Any) -> list[Any]:
    """按深度优先展开 multipart，返回所有叶子（非 multipart）部件。"""
    if msg.is_multipart():
        parts: list[Any] = []
        for sub in msg.get_payload():
            parts.extend(_iter_text_parts(sub))
        return parts
    return [msg]


def _mask_addr(addr: str) -> str:
    """审计日志脱敏：本地部分只留前 2 个字符（不足 2 全遮蔽）。"""
    addr = (addr or "").strip()
    if "@" not in addr:
        return "***"
    local, _, domain = addr.partition("@")
    prefix = local[:2] if len(local) >= 2 else ""
    return f"{prefix}***@{domain}"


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
        self._loop: asyncio.AbstractEventLoop | None = None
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
        if self.allowed:
            logger.info("email 入站白名单已启用：%d 个发件人", len(self.allowed))
        else:
            logger.warning("email allowed_senders 未配置，入站任务默认全部拒绝（禁止空即全放行）")
        if self._task is None:
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            self._loop = None

    async def _poll_loop(self) -> None:  # pragma: no cover - 真实 IMAP IO（无限轮询循环）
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
                self._process_message(data[0][1], f"mail-{mid.decode()}")

    def _extract_email(self, raw: bytes | str) -> tuple[str, str, str]:
        """解析 RFC822 报文：返回 (发件人地址, Subject, 正文文本)；空报文/无正文返回空。

        必须经 message_from_bytes（str 入口先编码为 bytes）：str 直传 message_from_string
        时，email 库对 8bit 内容用 raw-unicode-escape 编码，非 ASCII 正文会变成
        \\uXXXX 字面转义文本。policy.default 让 RFC2047 编码的头（Subject 等）自动解码。
        """
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        msg = message_from_bytes(raw, policy=email.policy.default)
        _, addr = parseaddr(str(msg.get("From") or ""))
        subject = str(msg.get("Subject") or "").strip()
        body = ""
        for part in _iter_text_parts(msg):
            if not part.get_content_type().startswith("text/"):
                continue
            try:
                body = str(part.get_content()).strip()
            except Exception:  # 未知 charset 等：回落 utf-8 宽松解码
                payload = part.get_payload(decode=True)
                body = (payload or b"").decode("utf-8", "replace").strip()
            if body:
                break
        return addr.strip(), subject, body

    def _sender_allowed(self, addr: str) -> bool:
        """白名单判定：空白名单默认拒绝；空/畸形地址拒绝；大小写不敏感比对。"""
        addr = addr.strip().lower()
        if not addr or "@" not in addr:
            return False
        return addr in self.allowed

    def _process_message(self, raw: bytes | str, msgid: str) -> bool:
        """处理单封邮件（RFC822 bytes 或 str）：解析 → 白名单校验 → 发布 im.message。

        未授权/空发件人/空白名单一律拒绝：仅记脱敏审计日志，不发布、不触发 Agent。
        返回是否发布。
        """
        addr, subject, body = self._extract_email(raw)
        if not self._sender_allowed(addr):
            logger.warning("[安全审计] email 入站拒绝未授权发件人：%s（msgid=%s）", _mask_addr(addr), msgid)
            return False
        if not body:
            logger.warning("[安全审计] email 入站拒绝：正文为空：%s（msgid=%s）", _mask_addr(addr), msgid)
            return False
        if self._loop is None:
            logger.error("email 插件未启动，无法发布入站消息（msgid=%s）", msgid)
            return False
        # 正文才是任务文本；Subject 仅作元数据前缀，避免标题被误当指令执行
        text = f"[邮件主题] {subject}\n\n{body}" if subject else body
        asyncio.run_coroutine_threadsafe(
            self.bus.publish(
                EventEnvelope(
                    topic=TOPIC_IM_MESSAGE,
                    payload=InboundMessage(
                        chat=f"email:{self.username}",
                        user=addr,
                        text=text,
                        task=text,
                        msgid=msgid,
                    ),
                    source="email",
                    scope=f"email:{self.username}",
                )
            ),
            self._loop,
        )
        return True
