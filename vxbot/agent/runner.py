"""Agent 调度器：订阅 im.message，限流串行地执行任务并回发进度与结果。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

from ..bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, TOPIC_IM_MESSAGE, MessageBus
from ..config import Config
from ..util import log
from .core import run_agent


@dataclass
class AgentEvent:
    """一次进度回调：msgid 关联到发起消息，event 是 run_agent 的进度字典。"""

    msgid: str
    event: dict[str, Any]


@dataclass
class AgentResult:
    """任务终态：msgid 关联到发起消息。"""

    msgid: str
    text: str


class TaskRunner:
    """消费 im.message：每会话串行、全局并发受限，执行完毕发 agent.result。"""

    def __init__(self, cfg: Config, client: OpenAI | None, bus: MessageBus):
        self.cfg = cfg
        self.client = client
        self.bus = bus
        self.semaphore = asyncio.Semaphore(max(1, cfg.wecom_max_concurrency))
        self.chat_locks: dict[str, asyncio.Lock] = {}
        bus.on(TOPIC_IM_MESSAGE, self._on_message)

    def _chat_lock(self, chat: str) -> asyncio.Lock:
        return self.chat_locks.setdefault(chat, asyncio.Lock())

    async def _on_message(self, msg) -> None:
        loop = asyncio.get_running_loop()

        def on_progress(event: dict[str, Any]) -> None:
            # run_agent 跑在工作线程里，跨线程回到事件循环再上总线
            loop.call_soon_threadsafe(self.bus.emit, TOPIC_AGENT_PROGRESS, AgentEvent(msg.msgid, event))

        agent_task = asyncio.create_task(
            asyncio.to_thread(run_agent, msg.task, self.cfg, self.client, on_progress, msg.attachments)
        )
        async with self.semaphore, self._chat_lock(msg.chat):
            timeout = float(getattr(self.cfg, "wecom_task_timeout", 0) or 0) or None
            done, _ = await asyncio.wait({agent_task}, timeout=timeout)
            if not done:
                agent_task.cancel()
                log(f"[harness] 任务超过最长执行时间（{self.cfg.wecom_task_timeout}s），已终止")
                self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msg.msgid, "任务超过最长执行时间，已终止。"))
                return
            try:
                result = str(agent_task.result())
            except Exception as exc:
                result = f"任务执行异常：{type(exc).__name__}: {exc}"
        self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msg.msgid, result))
