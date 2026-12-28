"""企微渠道 Gateway 桥（P0 第 4 块）：eventsource 契约化接入。

定位（决策 1/2/5）：外部世界 ↔ 总线的桥，不承载 SDK 长连接（仍由
WeComBridge/WeComPlugin 负责），Gateway 侧只做两件事：
- 入站映射：遗留 BusPlugin 信封（topic=im.message，payload=InboundMessage）
  转为 GatewayEnvelope 继续在网关侧流转（trace_id 沿用 correlation_id）；
- 出站发送：listen outbound.notify（JobRunner/AgentRunner 的告警与回复出口），
  经注入的 sender（生产环境为 WeComPlugin.send_text）发送，结果落 gateway.audit。

fail-closed 边界：
- 未注入 sender（测试/未配置渠道）→ 拒发并审计，绝不静默吞掉；
- 缺文本 / 缺目标 → 拒发并审计（对齐 #30 回退链口径：不静默不发）；
- sender 抛异常 → 审计失败，不影响事件链（handle 不向上抛）。
"""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from .contract import GatewayEnvelope, GatewayPlugin
from .jobrunner import TOPIC_GATEWAY_AUDIT

logger = logging.getLogger(__name__)

TOPIC_IM_MESSAGE = "im.message"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"

Sender = Callable[[str, str], Awaitable[Any]]  # (text, target) -> bool | str


def _audit(ok: bool, action: str, detail: str) -> GatewayEnvelope:
    """构造 gateway.audit 信封（channel 巡检唯一出口，必在白名单内）。"""
    return GatewayEnvelope(
        topic=TOPIC_GATEWAY_AUDIT,
        payload={"channel": "wecom", "action": action, "ok": ok, "detail": detail},
        source="gateway.wecom",
        event_kind=TOPIC_GATEWAY_AUDIT,
    )


def _send_ok(result: Any) -> bool:
    """sender 返回值归一：bool 直接用；str 按「失败/错误」字样判负。"""
    if isinstance(result, bool):
        return result
    text = str(result)
    return "失败" not in text and "错误" not in text


class WeComChannel(GatewayPlugin):
    """企微渠道 eventsource：入站映射 + 出站发送（复用 WeComPlugin.send_text）。"""

    name = "gateway.wecom"
    role = "eventsource"
    listen = (TOPIC_OUTBOUND_NOTIFY, TOPIC_IM_MESSAGE)
    priority = 10
    allowed_publish = (TOPIC_IM_MESSAGE, TOPIC_GATEWAY_AUDIT)

    def __init__(
        self,
        bus: Any,
        sender: Sender | None = None,
        *,
        token: str = "",
        allowed_targets: tuple[str, ...] = (),
        scope_prefix: str = "",
    ) -> None:
        super().__init__(bus)
        self.sender = sender
        self.token = token
        self.allowed_targets = tuple(allowed_targets)
        # 会话 scope 前缀：与遗留链路口径一致（f"{wecom_bot_id}:{chat}"），
        # 换机器人即换会话；不传则回退空串（仅按 chatid 定位目标，scope 留给上层）。
        self.scope_prefix = str(scope_prefix or "")

    # -- 入站映射 -----------------------------------------------------------
    def _map_inbound(self, envelope: GatewayEnvelope) -> GatewayEnvelope:
        """遗留入站（InboundMessage / dict / 其它）→ GatewayEnvelope：归一成 dict 并标记网关视角。"""
        if envelope.meta.get("gateway") == "wecom":
            return []  # type: ignore[return-value]  # 环回护栏：拒绝二次映射
        payload = envelope.payload
        if hasattr(payload, "model_dump"):
            payload = payload.model_dump()  # 遗留企微桥发的是 InboundMessage（不是 dict）
        if not isinstance(payload, dict):
            payload = {"raw": payload}
        # 遗留字段叫 chat（会话标识：单聊 single:<user>），出站寻址要的是 chatid
        # （单聊=userid，群聊=群 chatid），口径与企微桥 channel_for 一致。
        chat = str(payload.get("chat") or payload.get("chatid") or payload.get("target") or envelope.target or "")
        chattype = str(payload.get("chattype") or "single")
        user = str(payload.get("user") or "")
        chatid = str(payload.get("chatid") or "") or (user if chattype == "single" and user else chat)
        if chatid and payload.get("chatid") != chatid:
            payload = {**payload, "chatid": chatid}
        auth = dict(envelope.auth)
        if self.token and not auth.get("token"):
            auth["token"] = self.token
        return GatewayEnvelope(
            topic=TOPIC_IM_MESSAGE,
            payload=payload,
            source=envelope.source,
            target=chatid,
            reply_to=envelope.reply_to,
            correlation_id=envelope.trace_id,  # trace 贯穿：复用 correlation_id
            scope=f"{self.scope_prefix}:{chat}"
            if chat and self.scope_prefix
            else str(getattr(envelope, "scope", "") or ""),
            event_kind="im.message",
            auth=auth,
            meta={**envelope.meta, "gateway": "wecom"},
        )

    # -- 出站发送 -----------------------------------------------------------
    async def _send_notify(self, payload: Any) -> GatewayEnvelope:
        if not isinstance(payload, dict):
            return _audit(False, "outbound", f"payload 非 dict：{type(payload).__name__}")
        text = str(payload.get("text") or payload.get("content") or "")
        target = str(payload.get("target") or payload.get("chatid") or "")
        if not text:
            return _audit(False, "outbound", "拒发：文本为空")
        if not target:
            return _audit(False, "outbound", "拒发：缺少目标（target/chatid）")
        if self.allowed_targets and target not in self.allowed_targets:
            return _audit(False, "outbound", f"拒发：目标 {target} 不在白名单")
        if self.sender is None:
            return _audit(False, "outbound", "拒发：渠道未配置 sender（fail-closed）")
        try:
            result = await self.sender(text, target)
        except Exception as exc:  # noqa: BLE001 - 发送失败不得影响事件链
            logger.warning("企微出站发送异常：%s", exc)
            return _audit(False, "outbound", f"发送异常：{type(exc).__name__}: {exc}")
        ok = _send_ok(result)
        return _audit(ok, "outbound", f"target={target} result={result}")

    # -- 契约入口 -----------------------------------------------------------
    async def handle(self, envelope: GatewayEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        if envelope.topic == TOPIC_IM_MESSAGE:
            mapped = self._map_inbound(envelope)
            return mapped if isinstance(mapped, list) else [mapped]
        if envelope.topic == TOPIC_OUTBOUND_NOTIFY:
            return [await self._send_notify(envelope.payload)]
        return []
