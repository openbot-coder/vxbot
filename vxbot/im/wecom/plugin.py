"""企微渠道插件：包装 WeComBridge 的 SDK 长连接生命周期 + 出站 sender。"""

from __future__ import annotations

from typing import Any

from ...bus import BusPlugin, EventBus


class WeComPlugin(BusPlugin):
    """企微渠道插件：包装 WeComBridge 的 SDK 长连接生命周期。"""

    name = "wecom"
    topics = ()

    def __init__(self, bus: EventBus, cfg: Any) -> None:
        super().__init__(bus)
        from .bridge import WeComBridge

        self.bridge = WeComBridge(cfg, bus)
        self._register_sender()

    def _register_sender(self) -> None:
        """出站 sender：把 outbound 事件发到企微（target 即 chatid/userid）。"""
        dispatcher = self.bus._plugins.get("outbound_dispatcher")
        if dispatcher is not None:
            dispatcher.register_channel("wecom", self.send_text)
            dispatcher.register_channel("wecom:chat", self.send_text)

    async def send_text(self, text: str, chatid: str = "") -> str:
        target = chatid or getattr(self.bridge.cfg, "wecom_admin_userid", "") or ""
        if not target:
            return "错误：缺少企微发送目标（chatid/userid）"
        body = {"msgtype": "markdown", "markdown": {"content": text}}
        ok = await self.bridge._send_proactive(target, body)
        return "已发送到企微" if ok else "企微发送失败"

    async def start(self) -> None:
        await self.bridge.run()  # pragma: no cover - 长连接由 supervise 层驱动

    async def stop(self) -> None:
        # 长连接由 bridge 自身管理（supervise 层），这里不做强制关闭
        pass  # pragma: no cover - 无操作钩子
