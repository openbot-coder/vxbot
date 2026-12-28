"""P3 通用渠道基类：新渠道纯增行配置即可启用（不改 bootstrap/kernel）。

定位：外部协议 ↔ 网关总线的桥，与 P0 `WeComChannel` 同契约（eventsource）：
- 入站：`channel.<channel>.inbound` → `im.message` GatewayEnvelope
  （沿用 correlation_id 作为 trace_id，出站 auth 与 meta 标记来源渠道，
   对 payload 中凭证字段脱敏，避免明文 token 落事件库）；
- 出站：`outbound.notify` → 仅匹配本渠道 target 前缀或白名单的消息，
  经子类 `send(text, target)` 发出，结果（含失败）一律 `gateway.audit`。

`bootstrap.load_from_config` 已支持 `{"spec": "pkg.mod:Class", "options": {...}}`
反射装配，因此新增渠道只需在 `config.gateway.plugins` 增加一行配置。
"""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable

from .contract import GatewayEnvelope, GatewayPlugin
from .jobrunner import TOPIC_GATEWAY_AUDIT

logger = logging.getLogger(__name__)

TOPIC_IM_MESSAGE = "im.message"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"

Sender = Callable[[str, str], Awaitable[Any] | Any]
_SECRET_KEY = re.compile(r"token|secret|password|authorization|api[_-]?key", re.I)
_SECRET_VALUE = re.compile(
    r"(\b(?:token|secret|password|authorization|api[_-]?key)\s*[=:]\s*)\S+", re.I
)


def sanitize(payload: Any) -> Any:
    """递归剔除凭证字段与文本中的 `token=...`；只用于入站映射与审计 detail。"""
    if isinstance(payload, str):
        return _SECRET_VALUE.sub(r"\1***", payload)
    if isinstance(payload, dict):
        return {
            k: ("***" if _SECRET_KEY.search(str(k)) else sanitize(v))
            for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [sanitize(v) for v in payload]
    return payload


def _audit(channel: str, ok: bool, action: str, detail: str) -> GatewayEnvelope:
    return GatewayEnvelope(
        topic=TOPIC_GATEWAY_AUDIT,
        payload={
            "channel": channel,
            "action": action,
            "ok": ok,
            "detail": sanitize(detail),
        },
        source=f"gateway.{channel}",
        event_kind=TOPIC_GATEWAY_AUDIT,
    )


class BaseChannel(GatewayPlugin):
    """数据驱动的渠道 eventsource；子类只需定义 `channel`/`target_prefix`/`send`。"""

    role = "eventsource"
    priority = 10
    allowed_publish = (TOPIC_IM_MESSAGE, TOPIC_GATEWAY_AUDIT)
    channel: str = ""
    target_prefix: str = ""

    def __init__(
        self,
        bus: Any,
        *,
        token: str = "",
        allowed_targets: tuple[str, ...] | list[str] = (),
        sender: Sender | None = None,
        **options: Any,
    ) -> None:
        super().__init__(bus)
        if not self.channel:
            raise ValueError("channel 子类必须定义 channel 名称")
        self.name = f"gateway.{self.channel}"
        self.listen = (f"channel.{self.channel}.inbound", TOPIC_OUTBOUND_NOTIFY)
        self.token = token
        self.allowed_targets = tuple(allowed_targets)
        self.sender = sender
        self.options = options

    # -- 出站 ---------------------------------------------------------------
    def _matches(self, target: str) -> bool:
        if self.allowed_targets:
            return target in self.allowed_targets
        return bool(self.target_prefix) and target.startswith(self.target_prefix)

    async def send(self, text: str, target: str) -> Any:
        """默认走注入 sender；子类可覆盖为标准库协议实现。"""
        if self.sender is None:
            raise RuntimeError(f"{self.channel}: 未配置 sender（fail-closed）")
        result = self.sender(text, target)
        if hasattr(result, "__await__"):
            return await result
        return result

    async def _send_notify(self, payload: Any) -> GatewayEnvelope:
        if not isinstance(payload, dict):
            return _audit(self.channel, False, "outbound", f"payload 非 dict：{type(payload).__name__}")
        text = str(payload.get("text") or payload.get("content") or "")
        target = str(payload.get("target") or payload.get("chatid") or "")
        if not text:
            return _audit(self.channel, False, "outbound", "拒发：文本为空")
        if not target:
            return _audit(self.channel, False, "outbound", "拒发：缺少目标")
        if not self._matches(target):
            return _audit(self.channel, False, "outbound", f"拒发：目标 {target} 非本渠道")
        try:
            result = await self.send(text, target)
        except Exception as exc:  # noqa: BLE001 - 发送失败不得中断事件链
            logger.warning("%s 出站失败：%s", self.channel, exc)
            return _audit(self.channel, False, "outbound", f"发送异常：{type(exc).__name__}: {exc}")
        ok = (
            result is not False
            and "失败" not in str(result)
            and "错误" not in str(result)
            and "失败" not in str(payload.get("text", ""))
        )
        return _audit(self.channel, ok, "outbound", f"target={target} result={result}")

    # -- 入站 ---------------------------------------------------------------
    def inbound(
        self,
        payload: Any,
        *,
        target: str = "",
        reply_to: str = "",
        correlation_id: str = "",
        auth: dict[str, Any] | None = None,
    ) -> GatewayEnvelope:
        """外部消息 → GatewayEnvelope（trace 贯穿、凭证脱敏）。"""
        body = sanitize(payload if isinstance(payload, dict) else {"raw": payload})
        merged_auth = dict(auth or {})
        if self.token and not merged_auth.get("token"):
            merged_auth["token"] = self.token
        return GatewayEnvelope(
            topic=TOPIC_IM_MESSAGE,
            payload=body,
            source=self.name,
            target=target,
            reply_to=reply_to,
            correlation_id=correlation_id,
            event_kind=TOPIC_IM_MESSAGE,
            auth=merged_auth,
            meta={"gateway": self.channel},
        )

    async def handle(self, envelope: GatewayEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        if envelope.topic == TOPIC_OUTBOUND_NOTIFY:
            return [await self._send_notify(envelope.payload)]
        if envelope.topic != f"channel.{self.channel}.inbound":
            return []
        if envelope.meta.get("gateway") == self.channel:
            return []  # 环回护栏
        payload = envelope.payload
        corr = (
            envelope.correlation_id
            or (payload.get("trace_id", "") if isinstance(payload, dict) else "")
        )
        return [
            self.inbound(
                payload,
                target=envelope.target,
                reply_to=envelope.reply_to,
                correlation_id=corr,
                auth=envelope.auth,
            )
        ]
