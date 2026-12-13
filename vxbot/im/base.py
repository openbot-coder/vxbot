"""IM 适配器抽象：收进来是 im.message 事件，发出去是 agent.progress / agent.result。

另含提问/回答配对（QuestionBoard）：Agent 工具向用户提问后阻塞等待回答，
入站消息在桥层先问 Board「这是不是某个提问的回答」，是则直接投喂、不再进任务调度。
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Literal

from pydantic import BaseModel, Field

from ..bus import MessageBus


class MediaRef(BaseModel):
    """一条入站媒体：字节已由 IM 层落盘，Agent 拿到的是路径与元信息。"""

    kind: Literal["image", "file"]
    path: str  # 落盘路径（绝对路径）
    filename: str
    mime: str | None = None
    size: int = 0


class InboundMessage(BaseModel):
    """一条进来的用户消息；msgid 是与进度/结果事件对齐的关联键。"""

    chat: str
    user: str
    text: str
    task: str
    msgid: str
    attachments: list[MediaRef] = Field(default_factory=list)
    chattype: str = "single"  # single / group …：出站主动发消息时 single 用 userid 寻址


def format_answer(text: str, attachments: list[MediaRef] | None = None) -> str:
    """把用户回复（文本 + 附件引用）整理成提问回答的文本。"""
    lines = [str(text or "").strip() or "（无文字内容）"]
    for ref in attachments or []:
        label = "图片" if ref.kind == "image" else "文件"
        lines.append(f"[{label}] {ref.filename}")
    return "\n".join(lines)


class QuestionBoard:
    """提问/回答配对：按 (chat, user) 记录等待中的提问，下一条同会话消息即回答。

    同一 (chat, user) 同时只有一个等待中的提问；open 顶替旧提问时旧 future 会收到
    替代提示，不悬空。offer 只消费未完成的 future，超时/取消后的迟到消息落回正常调度。
    """

    def __init__(self) -> None:
        self._pending: dict[tuple[str, str], asyncio.Future] = {}

    def open(self, chat: str, user: str) -> asyncio.Future:
        """登记一个等待中的提问，返回承载回答的 future。"""
        key = (chat, user)
        old = self._pending.pop(key, None)
        if old is not None and not old.done():
            old.set_result("（该提问已被新的提问取代）")
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        return future

    def offer(self, chat: str, user: str, answer: str) -> bool:
        """有等待中的提问则投喂回答并返回 True（消息应被消费），否则返回 False。"""
        future = self._pending.pop((chat, user), None)
        if future is None or future.done():
            return False
        future.set_result(answer)
        return True

    def close(self, chat: str, user: str, future: asyncio.Future | None = None) -> None:
        """撤销等待中的提问（超时/取消收尾）；future 不匹配时不误删新提问。"""
        key = (chat, user)
        current = self._pending.get(key)
        if current is None:
            return
        if future is not None and current is not future:
            return
        self._pending.pop(key, None)
        if not current.done():
            current.cancel()


class IMAdapter(ABC):
    """IM 接入层的统一契约：连接、把用户消息发上总线、渲染回传的进度/结果。"""

    name = "im"

    def __init__(self, bus: MessageBus):
        self.bus = bus

    @abstractmethod
    async def run(self) -> None:
        """建立并维持连接，直到被取消。"""
