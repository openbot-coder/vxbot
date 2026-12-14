"""消息总线包：EventBus / EventEnvelope / 插件基类 / 事件存储 / 后端。

- core.py：总线内核（EventBus、EventEnvelope、EventEmitter、BusPlugin）；
- events.py：EventStore（events.db 事件 + schedules 持久化）；
- backends/：InProcessBackend（默认）与 NATSBackend（可选）。
"""

from __future__ import annotations

from .backends.inprocess import InProcessBackend
from .core import (
    STREAM_TOPICS,
    TOPIC_AGENT_PROGRESS,
    TOPIC_AGENT_RESULT,
    TOPIC_COMPACTED,
    TOPIC_IM_MESSAGE,
    TOPIC_OUTBOUND,
    TOPIC_TASK_COMPLETED,
    TOPIC_TASK_ERROR,
    TOPIC_TASK_STARTED,
    BusPlugin,
    Event,
    EventBackend,
    EventBus,
    EventEnvelope,
    MessageBus,
    new_event_id,
)

__all__ = [
    "STREAM_TOPICS",
    "TOPIC_AGENT_PROGRESS",
    "TOPIC_AGENT_RESULT",
    "TOPIC_COMPACTED",
    "TOPIC_IM_MESSAGE",
    "TOPIC_OUTBOUND",
    "TOPIC_TASK_COMPLETED",
    "TOPIC_TASK_ERROR",
    "TOPIC_TASK_STARTED",
    "BusPlugin",
    "Event",
    "EventBackend",
    "EventBus",
    "EventEnvelope",
    "InProcessBackend",
    "MessageBus",
    "new_event_id",
]
