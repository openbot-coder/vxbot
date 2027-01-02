"""GatewayScheduler + GatewayJobRunner 测试（issue #53 P0 第三块之一）。"""

from __future__ import annotations

import asyncio
import time as _time
from datetime import datetime

import pytest

from vxbot.bus.core import EventBus
from vxbot.gateway.contract import GatewayEnvelope
from vxbot.gateway.jobrunner import (
    ESCALATE_THRESHOLD,
    TOPIC_GATEWAY_AUDIT,
    TOPIC_GATEWAY_TICK,
    TOPIC_OUTBOUND_NOTIFY,
    TOPIC_SCHEDULE_FIRED,
    TOPIC_TASK_COMPLETED,
    TOPIC_TASK_ERROR,
    GatewayJobRunner,
    GatewayScheduler,
)
from vxbot.gateway.kernel import GatewayKernel
from vxbot.gateway.tasks import (
    ON_ERROR_SILENT,
    REGISTRY,
    ScheduleSpec,
    ScheduleTaskBase,
    register_task,
)


class EchoTask(ScheduleTaskBase):
    """成功任务：execute 返回固定结果（类属性便于测试改写）。"""

    name = "echo_task"
    schedule = ScheduleSpec.interval(seconds=3600)
    result: object = "ok"
    sleep: float = 0.0
    boom: bool = False

    def execute(self):
        if self.sleep:
            _time.sleep(self.sleep)
        if self.boom:
            raise RuntimeError("boom")
        return self.result


class SilentTask(EchoTask):
    name = "silent_task"
    on_error = ON_ERROR_SILENT
    schedule = ScheduleSpec.cron("0 0 9 * * *")


@pytest.fixture(autouse=True)
def _clean_registry():
    REGISTRY.clear()
    register_task(EchoTask)
    register_task(SilentTask)
    yield
    REGISTRY.clear()


def _env(topic: str, payload: dict) -> GatewayEnvelope:
    return GatewayEnvelope(topic=topic, payload=payload, source="test")


# ---------------------------------------------------------------------------
# GatewayScheduler：触发语义
# ---------------------------------------------------------------------------
class TestGatewayScheduler:
    def _make(self, task_names, clock=None):
        return GatewayScheduler(EventBus(), task_names=task_names, clock=clock or (lambda: 1000.0))

    def test_interval_due_from_start(self):
        sched = self._make(["echo_task"])
        asyncio.run(sched.start())  # started_at = 1000
        assert sched.tick(1100.0) == []  # 未到 3600s
        fired = sched.tick(4600.0)  # 距启动 3600s → 触发
        assert len(fired) == 1
        assert fired[0].topic == TOPIC_SCHEDULE_FIRED
        assert fired[0].event_kind == "schedule.fired"
        assert fired[0].payload["task"] == "echo_task"
        assert fired[0].source == "gateway.scheduler"

    def test_interval_rebases_after_fire(self):
        sched = self._make(["echo_task"])
        asyncio.run(sched.start())
        sched.tick(4600.0)  # 第一次触发
        assert sched.tick(4601.0) == []  # 刚触发过，未到下一周期
        assert sched.tick(8200.0)[0].payload["task"] == "echo_task"  # 距上次 3600s → 再触发

    def test_interval_before_start_uses_tick_now(self):
        sched = self._make(["echo_task"])  # 未 start
        assert sched.tick(13600.0) == []  # 无基准时以本次 now 起算：距离 0 < 3600

    def test_cron_same_second_dedup(self):
        sched = self._make(["silent_task"], clock=lambda: 0.0)
        # SilentTask cron "0 0 9 * * *"：今天本地 09:00:00 命中（本地时区口径）
        t9 = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
        first = sched.tick(t9)
        assert len(first) == 1 and first[0].payload["task"] == "silent_task"
        assert sched.tick(t9 + 0.2) == []  # 同秒去重
        assert sched.tick(t9 + 2.0) == []  # 09:00:02 不命中

    def test_once_fires_exactly_once(self):
        class OnceTask(ScheduleTaskBase):
            name = "once_task"
            schedule = ScheduleSpec.once(at=2000)

        register_task(OnceTask)
        sched = self._make(["once_task"])
        assert sched.tick(1999.0) == []  # 未到
        assert len(sched.tick(2000.0)) == 1  # 到点触发
        assert sched.tick(5000.0) == []  # 不重复触发

    def test_unregistered_task_audited_not_fired(self):
        sched = self._make(["ghost_task"])
        out = sched.tick(1000.0)
        assert len(out) == 1
        assert out[0].topic == TOPIC_GATEWAY_AUDIT
        assert out[0].payload == {"kind": "schedule_unknown_task", "task": "ghost_task"}

    def test_handle_returns_tick_result(self):
        sched = self._make(["echo_task"])
        asyncio.run(sched.start())
        assert sched.handle(_env(TOPIC_GATEWAY_TICK, {})) == []  # 未到点

    def test_handle_drives_fire(self):
        state = {"now": 1000.0}
        sched = self._make(["echo_task"], clock=lambda: state["now"])
        asyncio.run(sched.start())  # started_at = 1000
        assert sched.handle(_env(TOPIC_GATEWAY_TICK, {})) == []  # 未到点
        state["now"] = 4600.0
        out = sched.handle(_env(TOPIC_GATEWAY_TICK, {}))
        assert [e.topic for e in out] == [TOPIC_SCHEDULE_FIRED]


# ---------------------------------------------------------------------------
# GatewayJobRunner：执行与失败分派
# ---------------------------------------------------------------------------
class TestGatewayJobRunner:
    def _fired(self, task: str, trace: str = "tr-1") -> GatewayEnvelope:
        env = _env(TOPIC_SCHEDULE_FIRED, {"task": task})
        env.correlation_id = trace
        return env

    def test_success_with_result(self):
        runner = GatewayJobRunner(EventBus())
        out = asyncio.run(runner.handle(self._fired("echo_task")))
        assert len(out) == 1
        env = out[0]
        assert env.topic == TOPIC_TASK_COMPLETED and env.event_kind == "task.completed"
        assert env.payload == {"task": "echo_task", "result": "ok"}
        assert env.correlation_id == "tr-1"  # trace 贯穿
        assert env.source == "gateway.jobrunner"

    def test_skips_script_job_payload(self):
        runner = GatewayJobRunner(EventBus())
        env = _env(TOPIC_SCHEDULE_FIRED, {"kind": "script_job", "job": {"id": "x"}})
        assert asyncio.run(runner.handle(env)) == []

    def test_success_none_result_is_silent(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["echo_task"].result = None  # type: ignore[attr-defined]
        try:
            assert asyncio.run(runner.handle(self._fired("echo_task"))) == []
        finally:
            REGISTRY["echo_task"].result = "ok"  # type: ignore[attr-defined]

    def test_non_str_result_repr_fallback(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["echo_task"].result = {"k": 1}  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            assert out[0].payload["result"] == "{'k': 1}"
        finally:
            REGISTRY["echo_task"].result = "ok"  # type: ignore[attr-defined]

    def test_result_repr_failure_fallback(self):
        """repr() 本身抛异常的对象：兜底文案，不影响事件链。"""

        class Evil:
            def __repr__(self) -> str:
                raise TypeError("repr broken")

        runner = GatewayJobRunner(EventBus())
        REGISTRY["echo_task"].result = Evil()  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            assert "repr 失败" in out[0].payload["result"]
            assert out[0].topic == TOPIC_TASK_COMPLETED
        finally:
            REGISTRY["echo_task"].result = "ok"  # type: ignore[attr-defined]

    def test_execute_exception_dispatches_notify(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["echo_task"].boom = True  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            topics = [e.topic for e in out]
            assert topics == [TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT, TOPIC_OUTBOUND_NOTIFY]
            err = out[0].payload
            assert err["task"] == "echo_task" and "RuntimeError: boom" in err["error"]
            assert err["timeout"] is False and err["streak"] == 1
            assert out[2].payload["escalated"] is False  # notify 但未升级
        finally:
            REGISTRY["echo_task"].boom = False  # type: ignore[attr-defined]

    def test_silent_on_error_no_notify(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["silent_task"].boom = True  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("silent_task")))
            assert [e.topic for e in out] == [TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT]  # 无 notify
        finally:
            REGISTRY["silent_task"].boom = False  # type: ignore[attr-defined]

    def test_streak_escalates_even_for_silent(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["silent_task"].boom = True  # type: ignore[attr-defined]
        try:
            for i in range(1, ESCALATE_THRESHOLD + 1):
                out = asyncio.run(runner.handle(self._fired("silent_task")))
                if i < ESCALATE_THRESHOLD:
                    assert [e.topic for e in out] == [TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT]
                    assert out[0].payload["streak"] == i
                else:
                    assert out[-1].topic == TOPIC_OUTBOUND_NOTIFY  # 升级告警
                    notify = out[-1].payload
                    assert notify["escalated"] is True and notify["streak"] == 3
        finally:
            REGISTRY["silent_task"].boom = False  # type: ignore[attr-defined]

    def test_success_resets_streak(self):
        runner = GatewayJobRunner(EventBus())
        REGISTRY["echo_task"].boom = True  # type: ignore[attr-defined]
        asyncio.run(runner.handle(self._fired("echo_task")))  # streak=1
        REGISTRY["echo_task"].boom = False  # type: ignore[attr-defined]
        asyncio.run(runner.handle(self._fired("echo_task")))  # 成功 → 清零
        REGISTRY["echo_task"].boom = True  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            assert out[0].payload["streak"] == 1  # 从 1 重新计数
        finally:
            REGISTRY["echo_task"].boom = False  # type: ignore[attr-defined]

    def test_timeout_dispatches_failure(self):
        runner = GatewayJobRunner(EventBus(), timeout_override=0.01)
        REGISTRY["echo_task"].sleep = 0.5  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            assert [e.topic for e in out] == [TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT, TOPIC_OUTBOUND_NOTIFY]
            assert out[0].payload["timeout"] is True
            assert "执行超时" in out[0].payload["error"]
        finally:
            REGISTRY["echo_task"].sleep = 0.0  # type: ignore[attr-defined]

    def test_task_load_denied_audited(self):
        runner = GatewayJobRunner(EventBus())
        out = asyncio.run(runner.handle(self._fired("ghost_task")))
        assert len(out) == 1
        assert out[0].topic == TOPIC_GATEWAY_AUDIT
        assert out[0].payload["kind"] == "task_load_denied"
        assert "未登记" in out[0].payload["reason"]

    def test_missing_task_in_payload_audited(self):
        runner = GatewayJobRunner(EventBus())
        out = asyncio.run(runner.handle(_env(TOPIC_SCHEDULE_FIRED, {})))
        assert out[0].payload["kind"] == "fired_missing_task"

    def test_non_dict_payload_audited(self):
        runner = GatewayJobRunner(EventBus())
        out = asyncio.run(runner.handle(_env(TOPIC_SCHEDULE_FIRED, "junk")))
        assert out[0].payload["kind"] == "fired_missing_task"

    def test_override_timeout_applies(self):
        runner = GatewayJobRunner(EventBus(), timeout_override=99.0)
        REGISTRY["echo_task"].boom = True  # type: ignore[attr-defined]
        try:
            out = asyncio.run(runner.handle(self._fired("echo_task")))
            assert "RuntimeError" in out[0].payload["error"]  # override 不影响异常路径
        finally:
            REGISTRY["echo_task"].boom = False  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# 内核全链路：心跳 → fired → 执行 → 白名单出口
# ---------------------------------------------------------------------------
class TestKernelIntegration:
    def _setup(self, collected):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        state = {"now": 1000.0}
        sched = GatewayScheduler(bus, task_names=["echo_task"], clock=lambda: state["now"])
        runner = GatewayJobRunner(bus)
        kernel.register(sched)
        kernel.register(runner)
        bus.on(TOPIC_TASK_COMPLETED, lambda env: collected.append(env))
        bus.on(TOPIC_GATEWAY_AUDIT, lambda env: collected.append(env))
        bus.on(TOPIC_SCHEDULE_FIRED, lambda env: collected.append(env))
        asyncio.run(kernel.start())  # started_at = 1000
        state["now"] = 4600.0  # 推进时钟越过 interval 周期
        return bus

    def _drive(self, bus: EventBus) -> None:
        """发布心跳并等待全部在途 handler（含链式任务）跑完。"""

        async def _go():
            await bus.publish(_env(TOPIC_GATEWAY_TICK, {}))
            await bus.drain()

        asyncio.run(_go())

    def test_full_chain_tick_to_completed(self):
        collected: list[GatewayEnvelope] = []
        bus = self._setup(collected)
        self._drive(bus)
        topics = [e.topic for e in collected]
        assert TOPIC_SCHEDULE_FIRED in topics  # 白名单出口正常发布
        assert TOPIC_TASK_COMPLETED in topics  # JobRunner 产出经白名单发布
        assert TOPIC_GATEWAY_AUDIT not in topics  # 无越权/异常审计

    def test_full_chain_completed_payload(self):
        collected: list[GatewayEnvelope] = []
        bus = self._setup(collected)
        self._drive(bus)
        done = [e for e in collected if e.topic == TOPIC_TASK_COMPLETED]
        assert done and done[0].payload == {"task": "echo_task", "result": "ok"}
