"""TaskRunnerPlugin：订阅 im.message，驱动 run_agent，回写 progress/result。"""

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
        from ..agent.runner import TaskRunner

        self.runner = TaskRunner(cfg, bus, im_factory=im_factory)

    async def handle(self, envelope: EventEnvelope) -> None:
        """兼容插件协议：不主动订阅，实际处理由 TaskRunner 的 handler 完成。"""
