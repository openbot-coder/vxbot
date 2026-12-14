"""进程内后端：基于精简 EventEmitter，emit 同步不阻塞。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover - 仅类型检查，避免与 core 循环导入
    from ..core import EventEnvelope


class InProcessBackend:
    """进程内后端：基于精简 EventEmitter，emit 同步不阻塞。"""

    def __init__(self) -> None:
        from ..core import _AsyncEmitter  # 延迟导入：避免与 core 的循环依赖

        self._emitter = _AsyncEmitter()

    async def publish(self, envelope: EventEnvelope) -> bool:
        return self._emitter.emit(envelope.topic, envelope)

    def subscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.on(topic, handler)

    def unsubscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.off(topic, handler)

    async def drain(self) -> None:
        await self._emitter.wait_for_complete()
