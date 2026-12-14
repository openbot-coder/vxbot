"""SchedulerPlugin：once / interval / cron 定时任务，触发时往 bus 发 outbound 事件。

- 不引入 cron 依赖：支持标准 5 字段 cron 的最小子集（分 时 日 月 周，* 和具体值，逗号列表）。
- 任务不持久化到进程外：重启后需重新注册（第一阶段够用，未来可接 events.db）。
- 触发时 publish EventEnvelope(topic='outbound', target=渠道, payload=文本)。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..bus import BusPlugin, EventBus, EventEnvelope


@dataclass
class ScheduledJob:
    id: str
    kind: str  # once / interval / cron
    value: Any  # once: 时间戳；interval: 秒；cron: 表达式
    target: str  # 出站渠道 target
    text: str  # 消息内容
    last_run: float = 0.0


def _cron_match(expr: str, now: datetime) -> bool:
    """最小 cron 匹配：5 字段，* / 单值 / 逗号列表；日与周任一匹配即触发。"""
    fields = expr.split()
    if len(fields) != 5:  # pragma: no cover - 非法表达式防御
        return False
    values = (now.minute, now.hour, now.day, now.month, now.weekday() + 1)  # 周：1=周一

    def match(field: str, value: int) -> bool:
        if field == "*":
            return True
        return value in [int(x) for x in field.split(",") if x.strip().isdigit()]

    return (
        all(match(f, v) for f, v in zip(fields, values[:2]))
        and (match(fields[2], values[2]) or match(fields[4], values[4]))
        and match(fields[3], values[3])
    )


class SchedulerPlugin(BusPlugin):
    name = "scheduler"
    topics = ()

    def __init__(self, bus: EventBus, tick: float = 1.0) -> None:
        super().__init__(bus)
        self.tick = tick
        self.jobs: dict[str, ScheduledJob] = {}
        self._task: asyncio.Task[Any] | None = None

    def once(self, job_id: str, at: float, target: str, text: str) -> None:
        """一次性消息：at 为 Unix 时间戳。"""
        self.jobs[job_id] = ScheduledJob(job_id, "once", at, target, text)

    def interval(self, job_id: str, seconds: float, target: str, text: str) -> None:
        """间隔消息：每 seconds 秒发一次。"""
        self.jobs[job_id] = ScheduledJob(job_id, "interval", seconds, target, text)

    def cron(self, job_id: str, expr: str, target: str, text: str) -> None:
        """定时消息：5 字段 cron 表达式。"""
        self.jobs[job_id] = ScheduledJob(job_id, "cron", expr, target, text)

    def cancel(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick)
            now_ts = time.time()
            for job in list(self.jobs.values()):
                if not self._due(job, now_ts):
                    continue
                await self.bus.publish(
                    EventEnvelope(topic="outbound", target=job.target, payload=job.text, source="scheduler")
                )
                job.last_run = now_ts
                if job.kind == "once":
                    self.jobs.pop(job.id, None)

    def _due(self, job: ScheduledJob, now_ts: float) -> bool:
        if job.kind == "once":
            return now_ts >= float(job.value)
        if job.kind == "interval":
            return now_ts - job.last_run >= float(job.value)
        if job.kind == "cron":
            now = datetime.now()
            if _cron_match(str(job.value), now):
                minute_key = now.replace(second=0, microsecond=0).timestamp()
                return minute_key > job.last_run
        return False  # pragma: no cover - 未知任务类型防御
