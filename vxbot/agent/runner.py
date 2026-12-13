"""Agent 调度器：订阅 im.message，同一会话 steer 并入、不同会话并行执行。"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Any

from pydantic import BaseModel

from ..bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, TOPIC_IM_MESSAGE, MessageBus
from ..config import Config
from .core import Steer, run_agent

logger = logging.getLogger(__name__)

STEER_NOTICE = "已并入进行中的任务：补充内容已注入当前对话，结果将随当前任务的回复送达。"


class AgentEvent(BaseModel):
    """一次进度回调：msgid 关联到发起消息，event 是 run_agent 的进度字典。"""

    msgid: str
    event: dict[str, Any]


class AgentResult(BaseModel):
    """任务终态：msgid 关联到发起消息。"""

    msgid: str
    text: str


class TaskRunner:
    """消费 im.message：同一会话的后续消息 steer 并入进行中的任务，不同会话并行（受全局并发上限）。

    race 语义：任务收尾时仍未被消费的 steer 补充会转成新任务继续执行，消息不会丢失。
    """

    def __init__(self, cfg: Config, bus: MessageBus, im_factory=None):
        self.cfg = cfg
        self.bus = bus
        # im_factory(msg) → 出站交互通道（桥层绑定会话），供 ask_user_question/send_user_file 使用
        self.im_factory = im_factory
        self.semaphore = asyncio.Semaphore(max(1, cfg.wecom_max_concurrency))
        self.chat_runs: dict[str, Steer] = {}
        bus.on(TOPIC_IM_MESSAGE, self._on_message)

    async def _on_message(self, msg) -> None:
        running = self.chat_runs.get(msg.chat)
        if running is not None:
            running.add(msg)
            # 不立即回结果：补充消息的气泡由任务收尾时统一收口（已并入 → 提示；未消费 → 新任务）
            self.bus.emit(
                TOPIC_AGENT_PROGRESS,
                AgentEvent(msgid=msg.msgid, event={"phase": "steered", "turn": 0, "description": STEER_NOTICE}),
            )
            return
        await self._run_root(msg)

    async def _execute(self, msg, steer: Steer | None) -> str:
        """执行单个任务；超时/异常都包装成文本返回，便于统一发 result。"""
        loop = asyncio.get_running_loop()

        def on_progress(event: dict[str, Any]) -> None:
            # 工具跑在 AnyIO 工作线程里（pydantic-ai 同步工具）：必须回到事件循环再发总线，
            # 否则 pyee 在工作线程里找不到 event loop
            loop.call_soon_threadsafe(self.bus.emit, TOPIC_AGENT_PROGRESS, AgentEvent(msgid=msg.msgid, event=event))

        im = self.im_factory(msg) if self.im_factory is not None else None
        # 会话 scope = channel + 会话标识：单聊=同用户（single:user）、群聊=同群（chatid）；
        # 换机器人（channel=wecom_bot_id）即换会话，多 channel 共享 sessions.db 也不串
        channel = str(getattr(self.cfg, "wecom_bot_id", "") or "wecom")
        scope = f"{channel}:{msg.chat}"
        agent_task = asyncio.create_task(
            run_agent(msg.task, self.cfg, on_progress, msg.attachments, steer, im=im, scope=scope)
        )
        timeout = float(getattr(self.cfg, "wecom_task_timeout", 0) or 0) or None
        done, _ = await asyncio.wait({agent_task}, timeout=timeout)
        if not done:
            agent_task.cancel()
            with suppress(asyncio.CancelledError):
                await agent_task  # 等取消收尾完成（run_agent 的保底落盘）
            logger.warning(f"[harness] 任务超过最长执行时间（{self.cfg.wecom_task_timeout}s），已终止")
            return "任务超过最长执行时间，已终止。"
        try:
            return str(agent_task.result())
        except Exception as exc:
            return f"任务执行异常：{type(exc).__name__}: {exc}"

    async def _run_root(self, msg) -> None:
        steer = Steer()
        self.chat_runs[msg.chat] = steer
        try:
            async with self.semaphore:
                result = await self._execute(msg, steer)
            self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msgid=msg.msgid, text=result))
        finally:
            self.chat_runs.pop(msg.chat, None)
            consumed, pending = list(steer.consumed), steer.take_pending()
        # 已并入的补充消息：关闭其气泡（结果随主任务送达）
        for item in consumed:
            self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msgid=item.msgid, text=STEER_NOTICE))
        # 收尾 race 窗口里未消费的补充消息：转成新任务继续执行，不丢消息
        for item in pending:
            await self._run_root(item)
