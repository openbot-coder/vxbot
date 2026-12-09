"""IM 适配器抽象：收进来是 im.message 事件，发出去是 agent.progress / agent.result。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from ..bus import MessageBus


@dataclass
class InboundMessage:
    """一条进来的用户消息；msgid 是与进度/结果事件对齐的关联键。"""

    chat: str
    user: str
    text: str
    task: str
    msgid: str


class IMAdapter(ABC):
    """IM 接入层的统一契约：连接、把用户消息发上总线、渲染回传的进度/结果。"""

    name = "im"

    def __init__(self, bus: MessageBus):
        self.bus = bus

    @abstractmethod
    async def run(self) -> None:
        """建立并维持连接，直到被取消。"""
