"""插件实现：TaskRunnerPlugin / WeComPlugin / OutboundDispatcher。

包装现有 TaskRunner/WeComBridge 逻辑，不改动其内部语义（steer/race/流式），
只把「订阅 topic / 处理 / 回复」的接线收敛到 BusPlugin 接口。
"""

from __future__ import annotations

from typing import Any

from ..bus import BusPlugin, EventBus, EventEnvelope


class TaskRunnerPlugin(BusPlugin):
    """核心插件：订阅 im.message，驱动 run_agent，回写 progress/result。"""

    name = "task_runner"
    topics = ()  # TaskRunner 构造时自行 bus.on(TOPIC_IM_MESSAGE)，避免重复订阅
    core = True

    def __init__(self, bus: EventBus, cfg: Any, im_factory: Any = None) -> None:
        super().__init__(bus)
        from .runner import TaskRunner

        self.runner = TaskRunner(cfg, bus, im_factory=im_factory)

    async def handle(self, envelope: EventEnvelope) -> None:
        """兼容插件协议：不主动订阅，实际处理由 TaskRunner 的 handler 完成。"""


class WeComPlugin(BusPlugin):
    """企微渠道插件：包装 WeComBridge 的 SDK 长连接生命周期。"""

    name = "wecom"
    topics = ()

    def __init__(self, bus: EventBus, cfg: Any) -> None:
        super().__init__(bus)
        from ..im.wecom.bridge import WeComBridge

        self.bridge = WeComBridge(cfg, bus)

    async def start(self) -> None:
        await self.bridge.run()  # pragma: no cover - 长连接由 supervise 层驱动

    async def stop(self) -> None:
        # 长连接由 bridge 自身管理（supervise 层），这里不做强制关闭
        pass  # pragma: no cover - 无操作钩子


class OutboundDispatcher(BusPlugin):
    """出站插件：订阅 outbound topic，按 target 路由到渠道插件。"""

    name = "outbound_dispatcher"
    topics = ("outbound",)

    def __init__(self, bus: EventBus) -> None:
        super().__init__(bus)
        self._channels: dict[str, Any] = {}

    def register_channel(self, name: str, sender: Any) -> None:
        self._channels[name] = sender

    async def handle(self, envelope: EventEnvelope) -> None:
        sender = self._channels.get(envelope.target)
        if sender is None:
            return
        payload = envelope.payload
        if isinstance(payload, str):
            content = payload
        elif isinstance(payload, dict):
            content = str(payload.get("text", payload.get("content", payload)))
        else:
            content = str(getattr(payload, "text", payload))  # pragma: no cover - 其他载荷形态
        result = sender(content)
        if hasattr(result, "__await__"):
            await result
