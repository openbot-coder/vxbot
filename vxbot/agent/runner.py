"""Agent 调度器：订阅 im.message，同一会话 steer 并入、不同会话并行执行。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

from ..bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, TOPIC_IM_MESSAGE, MessageBus
from ..config import Config
from ..util import log
from .core import Steer, build_user_content, run_agent

STEER_NOTICE = "已并入进行中的任务：补充内容已注入当前对话，结果将随当前任务的回复送达。"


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


def steer_content(msg) -> Any:
    """steer 注入的内容：原文本 + 媒体（图片仍以视觉内容进入对话）。"""
    lines = [msg.text or "（补充消息，无文字内容）"]
    for ref in msg.attachments or []:
        label = "图片" if ref.kind == "image" else "文件"
        lines.append(f"[{label}] {ref.path}（{ref.filename}）")
    return build_user_content("\n".join(lines), msg.attachments)


class TaskRunner:
    """消费 im.message：同一会话的后续消息 steer 并入进行中的任务，不同会话并行（受全局并发上限）。"""

    def __init__(self, cfg: Config, client: OpenAI | None, bus: MessageBus):
        self.cfg = cfg
        self.client = client
        self.bus = bus
        self.semaphore = asyncio.Semaphore(max(1, cfg.wecom_max_concurrency))
        self.chat_runs: dict[str, Steer] = {}
        bus.on(TOPIC_IM_MESSAGE, self._on_message)

    async def _on_message(self, msg) -> None:
        running = self.chat_runs.get(msg.chat)
        if running is not None:
            running.add(steer_content(msg))
            self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msg.msgid, STEER_NOTICE))
            return
        loop = asyncio.get_running_loop()

        def on_progress(event: dict[str, Any]) -> None:
            # run_agent 跑在工作线程里，跨线程回到事件循环再上总线
            loop.call_soon_threadsafe(self.bus.emit, TOPIC_AGENT_PROGRESS, AgentEvent(msg.msgid, event))

        steer = Steer()
        self.chat_runs[msg.chat] = steer
        try:
            async with self.semaphore:
                agent_task = asyncio.create_task(
                    asyncio.to_thread(run_agent, msg.task, self.cfg, self.client, on_progress, msg.attachments, steer)
                )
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
        finally:
            self.chat_runs.pop(msg.chat, None)
