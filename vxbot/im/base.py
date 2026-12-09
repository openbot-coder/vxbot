"""IM 适配器抽象：收进来是 im.message 事件，发出去是 agent.progress / agent.result。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..bus import MessageBus


@dataclass
class MediaRef:
    """一条入站媒体：字节已由 IM 层落盘，Agent 拿到的是路径与元信息。"""

    kind: str  # image / file
    path: str  # 落盘路径（绝对路径）
    filename: str
    mime: str | None = None
    size: int = 0


@dataclass
class InboundMessage:
    """一条进来的用户消息；msgid 是与进度/结果事件对齐的关联键。"""

    chat: str
    user: str
    text: str
    task: str
    msgid: str
    attachments: list[MediaRef] = field(default_factory=list)


class IMAdapter(ABC):
    """IM 接入层的统一契约：连接、把用户消息发上总线、渲染回传的进度/结果。"""

    name = "im"

    def __init__(self, bus: MessageBus):
        self.bus = bus

    @abstractmethod
    async def run(self) -> None:
        """建立并维持连接，直到被取消。"""
