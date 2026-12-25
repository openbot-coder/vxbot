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
        # 回退链（issue #30）：显式 chatid > 管理员 userid（wecom.admin_userid，
        # 经 Config.wecom_admin_userid 加载）> allow_from 白名单唯一项；
        # 仍无则显式报错，绝不静默不发
        cfg = self.bridge.cfg
        target = chatid or str(getattr(cfg, "wecom_admin_userid", "") or "")
        if not target:
            allow_raw = str(getattr(cfg, "wecom_allow_from", "") or "")
            allow_items = [u.strip() for u in allow_raw.split(",") if u.strip() and u.strip() != "*"]
            # 含 "*"（所有人开放）时语义不明，不作唯一项兜底
            if "*" not in {u.strip() for u in allow_raw.split(",")} and len(allow_items) == 1:
                target = allow_items[0]
        if not target:
            return "错误：缺少企微发送目标（chatid/userid），且未配置 wecom.admin_userid 或唯一 allow_from"
        body = {"msgtype": "markdown", "markdown": {"content": text}}
        ok = await self.bridge._send_proactive(target, body)
        return "已发送到企微" if ok else "企微发送失败"

    async def start(self) -> None:
        self._register_sender()  # 兜底：__init__ 时 dispatcher 可能尚未注册，启动时补一次
        # 长连接由 serve() 的 supervise(bridge.run) 驱动。此前这里直接
        # await self.bridge.run()——长连接主循环永不返回，导致
        # bus.start_plugins() 卡死在首个插件，后续 task_runner/outbound/
        # scheduler 全部得不到启动机会（2026-12-16 调度器静默失效第四层根因）。
        return

    async def stop(self) -> None:
        # 长连接由 bridge 自身管理（supervise 层），这里不做强制关闭
        pass  # pragma: no cover - 无操作钩子
