"""GatewayScheduler + GatewayJobRunner 最小实现（issue #53 P0 第三块之一）。

架构口径（决策 1/2/3/6，全部走总线与白名单，零旁路）：
- `gateway.tick` 为内核级心跳 topic：宿主进程周期性发布心跳信封（P1 与
  内核心跳整合）；GatewayScheduler（eventsource，priority 10）listen 心跳，
  在 handle 中做触发检查，命中即产出 `schedule.fired` 信封交内核白名单发布；
- GatewayJobRunner（transducer，priority 100）listen `schedule.fired`，
  **显式登记制**加载任务（load_task：未登记/校验失败拒载），asyncio.to_thread
  + wait_for(timeout) 执行（不阻塞事件循环，对齐 issue #27 教训），handle 为
  async 形态（内核 _listener 支持 awaitable 返回）；
- execute 返回 None = 静默跳过（决策 6，不产出）；非 None 产出
  `task.completed` 信封（payload 以 repr 兜底保证可落库）；
- 失败分派：`task.error` + `gateway.audit` 落库；on_error=notify 时发
  `outbound.notify` 告警；连续失败 >= ESCALATE_THRESHOLD 时无论 on_error
  取值都发升级告警（escalated=True，安全网优先于静默配置）；
- P0 边界（明示）：interval/cron/once 的触发状态不持久化（进程重启即重置，
  interval 基准为内核启动时刻）；to_thread 超时后线程无法强杀（对齐 #26
  口径，P1 评估进程池）；脚本任务持久化由 script_schedule 的 schedules 表负责。

存量迁移口径：仅 vxbot 内部登记制任务迁入；框架级定时任务不纳入。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

from vxbot.gateway.contract import ROLE_EVENTSOURCE, GatewayEnvelope, GatewayPlugin
from vxbot.gateway.script_schedule import cron_matches
from vxbot.gateway.tasks import (
    KIND_CRON,
    KIND_INTERVAL,
    ON_ERROR_NOTIFY,
    REGISTRY,
    ScheduleTaskBase,
    load_task,
    run_task_once,
)

logger = logging.getLogger(__name__)

TOPIC_GATEWAY_TICK = "gateway.tick"  # 内核级心跳（宿主周期发布，P1 整合）
TOPIC_SCHEDULE_FIRED = "schedule.fired"
TOPIC_TASK_COMPLETED = "task.completed"
TOPIC_TASK_ERROR = "task.error"
TOPIC_GATEWAY_AUDIT = "gateway.audit"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"  # 告警出口（JobRunner 白名单内）

ESCALATE_THRESHOLD = 3  # 连续失败升级告警阈值


def _safe_payload(value: Any) -> str:
    """执行结果兜底序列化：保证 payload 可落库（repr 足够诊断用）。"""
    try:
        return value if isinstance(value, str) else repr(value)
    except Exception as exc:  # noqa: BLE001 - repr 失败也不得影响事件链
        return f"<repr 失败：{type(exc).__name__}>"


class GatewayScheduler(GatewayPlugin):
    """定时任务触发源（eventsource）：listen gateway.tick 心跳，产出 schedule.fired。

    触发语义（与 ScheduleSpec 对齐）：
    - interval：距上次触发（或内核启动时刻）>= seconds；
    - cron：cron_matches(expr, now) 命中，同秒去重（心跳密于 1s 不重复触发）；
    - once：now >= at 且整个生命周期只触发一次。

    未登记任务（REGISTRY 查无）跳过触发并发 gateway.audit（登记制 fail-closed）。
    """

    name = "gateway.scheduler"
    role = ROLE_EVENTSOURCE
    priority = 10
    listen = (TOPIC_GATEWAY_TICK,)
    allowed_publish = (TOPIC_SCHEDULE_FIRED, TOPIC_GATEWAY_AUDIT)

    def __init__(self, bus: Any, task_names: list[str] | None = None, clock: Any = None) -> None:
        super().__init__(bus)
        self.task_names: list[str] = list(task_names or [])
        self._clock = clock or time.time
        self._started_at: float | None = None
        self._last_fired: dict[str, float] = {}

    async def start(self) -> None:
        self._started_at = self._clock()

    def handle(self, envelope: GatewayEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        return self.tick(self._clock())

    def tick(self, now: float | None = None) -> list[GatewayEnvelope]:
        """触发检查（心跳驱动；now 可注入便于测试）。"""
        now = self._clock() if now is None else now
        out: list[GatewayEnvelope] = []
        for name in self.task_names:
            cls = REGISTRY.get(name)
            if cls is None:
                out.append(
                    GatewayEnvelope(
                        topic=TOPIC_GATEWAY_AUDIT,
                        payload={"kind": "schedule_unknown_task", "task": name},
                        source=self.name,
                        event_kind="gateway.audit",
                    )
                )
                continue
            spec = cls.schedule
            if spec.kind == KIND_INTERVAL:
                base = self._last_fired.get(name, self._started_at if self._started_at is not None else now)
                due = (now - base) >= spec.seconds
            elif spec.kind == KIND_CRON:
                last = self._last_fired.get(name)
                if last is not None and (now - last) < 1.0:
                    continue  # 同秒去重
                due = cron_matches(spec.expr, datetime.fromtimestamp(now))
            else:  # once
                due = now >= (spec.at or 0) and name not in self._last_fired
            if not due:
                continue
            self._last_fired[name] = now
            out.append(
                GatewayEnvelope(
                    topic=TOPIC_SCHEDULE_FIRED,
                    payload={"task": name, "schedule": spec.to_kwargs()},
                    source=self.name,
                    event_kind="schedule.fired",
                )
            )
        return out


class GatewayJobRunner(GatewayPlugin):
    """任务执行器（transducer）：listen schedule.fired，登记制加载 + timeout 执行。

    - handle 为 async（内核 _listener 支持 awaitable 返回），wait_for +
      to_thread 保证不阻塞事件循环（issue #27 教训）；
    - 返回信封全部交 kernel.dispatch 走白名单（决策 5，零旁路）；
    - 连续失败计数按任务名维护，>= ESCALATE_THRESHOLD 升级告警（安全网）。
    """

    name = "gateway.jobrunner"
    role = "transducer"
    listen = (TOPIC_SCHEDULE_FIRED,)
    allowed_publish = (TOPIC_TASK_COMPLETED, TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT, TOPIC_OUTBOUND_NOTIFY)

    def __init__(
        self,
        bus: Any,
        timeout_override: float | None = None,
        escalate_threshold: int = ESCALATE_THRESHOLD,
        *,
        token: str = "",
    ) -> None:
        super().__init__(bus)
        self.timeout_override = timeout_override
        self.escalate_threshold = escalate_threshold
        self.token = token
        self._fail_streak: dict[str, int] = {}

    async def handle(self, envelope: GatewayEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        name = ""
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        if payload.get("kind") == "script_job":
            return []
        name = payload.get("task", "")
        trace = envelope.correlation_id
        if not name:
            return [self._audit_envelope("fired_missing_task", {"trace_id": trace})]
        try:
            task = load_task(name)
        except ValueError as exc:
            return [self._audit_envelope("task_load_denied", {"task": name, "reason": str(exc), "trace_id": trace})]
        timeout = self.timeout_override or task.timeout
        try:
            _, result = await asyncio.wait_for(asyncio.to_thread(run_task_once, task), timeout=timeout)
        except asyncio.TimeoutError:
            return self._failure_envelopes(task, f"执行超时（>{timeout}s）", trace, timeout=True)
        except Exception as exc:  # noqa: BLE001 - setup/execute/teardown 任意异常都按失败分派
            return self._failure_envelopes(task, f"{type(exc).__name__}: {exc}", trace, timeout=False)
        self._fail_streak[name] = 0
        if result is None:
            return []  # 静默跳过（决策 6）：不产出
        return [
            GatewayEnvelope(
                topic=TOPIC_TASK_COMPLETED,
                payload={"task": name, "result": _safe_payload(result)},
                source=self.name,
                correlation_id=trace,
                event_kind="task.completed",
            )
        ]

    # -- 失败分派 -----------------------------------------------------------
    def _failure_envelopes(
        self, task: ScheduleTaskBase, reason: str, trace: str, *, timeout: bool
    ) -> list[GatewayEnvelope]:
        name = task.name
        streak = self._fail_streak.get(name, 0) + 1
        self._fail_streak[name] = streak
        info = {"task": name, "error": reason, "timeout": timeout, "streak": streak, "trace_id": trace}
        out = [
            GatewayEnvelope(
                topic=TOPIC_TASK_ERROR,
                payload=info,
                source=self.name,
                correlation_id=trace,
                event_kind="task.error",
            ),
            self._audit_envelope("task_failed", info),
        ]
        escalated = streak >= self.escalate_threshold
        if escalated or task.on_error == ON_ERROR_NOTIFY:
            out.append(
                GatewayEnvelope(
                    topic=TOPIC_OUTBOUND_NOTIFY,
                    payload={**info, "escalated": escalated},
                    source=self.name,
                    correlation_id=trace,
                    event_kind="outbound",
                    auth={"token": self.token},
                )
            )
        if escalated:
            logger.error(f"定时任务连续失败 {streak} 次，已升级告警：{name}")
        return out

    def _audit_envelope(self, kind: str, payload: dict[str, Any]) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_GATEWAY_AUDIT,
            payload={"kind": kind, **payload},
            source=self.name,
            event_kind="gateway.audit",
        )
