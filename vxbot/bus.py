"""消息总线：进程内异步事件分发，API 对齐 pyee（on / once / off / emit）。"""

from __future__ import annotations

import logging
from typing import Any, Callable

from pyee.asyncio import AsyncIOEventEmitter

logger = logging.getLogger(__name__)

# 事件主题：IM 与 Agent 之间只通过这几条事件交流
TOPIC_IM_MESSAGE = "im.message"  # 载荷 InboundMessage：用户消息进 Agent
TOPIC_AGENT_PROGRESS = "agent.progress"  # 载荷 AgentEvent：执行进度回 IM
TOPIC_AGENT_RESULT = "agent.result"  # 载荷 AgentResult：最终结果回 IM


class MessageBus:
    """进程内事件总线（pyee.AsyncIOEventEmitter 内核）。

    emit 不阻塞：async handler 会被调度成任务后台执行；drain() 等待全部在途
    handler（含 handler 里嵌套 emit 的）执行完，测试与优雅退出用。
    """

    def __init__(self) -> None:
        self._emitter = AsyncIOEventEmitter()
        self._emitter.on("error", self._on_error)

    @staticmethod
    def _on_error(exc: Exception) -> None:
        logger.error(f"消息总线 handler 异常：{type(exc).__name__}: {exc}")

    def on(self, topic: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._emitter.on(topic, handler)
        return handler

    def once(self, topic: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._emitter.once(topic, handler)
        return handler

    def off(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.remove_listener(topic, handler)

    def emit(self, topic: str, payload: Any) -> bool:
        return self._emitter.emit(topic, payload)

    async def drain(self) -> None:
        await self._emitter.wait_for_complete()
