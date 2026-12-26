"""ScheduleTaskBase 与显式登记制测试（issue #53 决策 6）。"""

from __future__ import annotations

import pytest

from vxbot.gateway.tasks import (
    ON_ERROR_NOTIFY,
    ON_ERROR_SILENT,
    REGISTRY,
    ScheduleSpec,
    ScheduleTaskBase,
    describe_registry,
    load_task,
    register_task,
    run_task_once,
    validate_task_class,
)


class LoggingTask(ScheduleTaskBase):
    """测试桩：记录生命周期调用与产出。"""

    name = "logging_task"
    schedule = ScheduleSpec.interval(seconds=60)
    timeout = 30.0
    on_error = ON_ERROR_NOTIFY

    def __init__(self, **options):
        super().__init__(**options)
        self.calls: list[str] = []
        self.result: object = "done"

    def setup(self) -> None:
        self.calls.append("setup")

    def execute(self):
        self.calls.append("execute")
        return self.result

    def teardown(self) -> None:
        self.calls.append("teardown")


@pytest.fixture(autouse=True)
def _clean_registry():
    REGISTRY.clear()
    yield
    REGISTRY.clear()


# ---------------------------------------------------------------------------
# ScheduleSpec
# ---------------------------------------------------------------------------
class TestScheduleSpec:
    def test_factories_and_kwargs(self):
        assert ScheduleSpec.once(1000).to_kwargs() == {"kind": "once", "kwargs": {"at": 1000}}
        assert ScheduleSpec.interval(30).to_kwargs() == {"kind": "interval", "kwargs": {"seconds": 30}}
        assert ScheduleSpec.cron("0 0 9 * * *").to_kwargs() == {"kind": "cron", "kwargs": {"expr": "0 0 9 * * *"}}

    def test_validate_kind(self):
        assert "kind 非法" in (ScheduleSpec(kind="weekly").validate() or "")

    def test_validate_once(self):
        assert "正整数 at" in (ScheduleSpec.once(0).validate() or "")
        assert "正整数 at" in (ScheduleSpec(kind="once", at="t").validate() or "")
        assert "正整数 at" in (ScheduleSpec(kind="once", at=True).validate() or "")
        assert ScheduleSpec.once(5).validate() is None

    def test_validate_interval(self):
        assert "正数 seconds" in (ScheduleSpec.interval(0).validate() or "")
        assert "正数 seconds" in (ScheduleSpec(kind="interval", seconds="x").validate() or "")
        assert "正数 seconds" in (ScheduleSpec(kind="interval", seconds=True).validate() or "")
        assert ScheduleSpec.interval(0.5).validate() is None

    def test_validate_cron(self):
        assert "非空 expr" in (ScheduleSpec.cron("").validate() or "")
        assert "非空 expr" in (ScheduleSpec.cron("   ").validate() or "")
        assert ScheduleSpec.cron("* * * * * *").validate() is None


# ---------------------------------------------------------------------------
# validate_task_class / register_task
# ---------------------------------------------------------------------------
class TestRegisterTask:
    def test_register_and_load_roundtrip(self):
        assert register_task(LoggingTask) is LoggingTask
        task = load_task("logging_task", timeout=10.0)
        assert task.timeout == 10.0 and task.name == "logging_task"

    def test_reject_not_subclass(self):
        class NotTask:
            name = "x"

        assert "未继承拒载" in (validate_task_class(NotTask) or "")

    def test_reject_missing_name(self):
        class NoName(ScheduleTaskBase):
            schedule = ScheduleSpec.interval(seconds=1)

        assert "非空 name" in (validate_task_class(NoName) or "")
        with pytest.raises(ValueError, match="登记被拒绝"):
            register_task(NoName)

    def test_reject_bad_schedule(self):
        class BadSpec(ScheduleTaskBase):
            name = "bad_spec"
            schedule = 3  # 非 ScheduleSpec 形态

        assert "ScheduleSpec" in (validate_task_class(BadSpec) or "")

    def test_reject_invalid_schedule_value(self):
        class BadValue(ScheduleTaskBase):
            name = "bad_value"
            schedule = ScheduleSpec.cron("")

        assert "schedule 非法" in (validate_task_class(BadValue) or "")

    def test_reject_bad_on_error(self):
        class BadOnError(ScheduleTaskBase):
            name = "bad_on_error"
            schedule = ScheduleSpec.interval(seconds=1)
            on_error = "shout"

        assert "on_error 非法" in (validate_task_class(BadOnError) or "")

    def test_reject_bad_timeout(self):
        for bad in (0, -1.0, "x", True):

            class BadTimeout(ScheduleTaskBase):
                name = "bad_timeout"
                schedule = ScheduleSpec.interval(seconds=1)
                timeout = bad

            assert "timeout" in (validate_task_class(BadTimeout) or "")

    def test_duplicate_name_rejected(self):
        register_task(LoggingTask)
        with pytest.raises(ValueError, match="重名"):
            register_task(LoggingTask)

    def test_load_unregistered_rejected(self):
        with pytest.raises(ValueError, match="未登记"):
            load_task("ghost")


class StubOptions:
    """用于测 load_task 的类校验拒绝路径：REGISTRY 里塞坏类。"""


class TestLoadTask:
    def test_runtime_corruption_rejected(self):
        """登记后类被改坏（如 name 清空）→ 加载时再校验拒绝（用独立类避免污染共享桩）。"""

        class Victim(ScheduleTaskBase):
            name = "victim_task"
            schedule = ScheduleSpec.interval(seconds=60)

        register_task(Victim)
        Victim.name = ""
        with pytest.raises(ValueError, match="加载被拒绝"):
            load_task("victim_task")

    def test_unknown_option_rejected(self):
        register_task(LoggingTask)
        with pytest.raises(AttributeError, match="无属性"):
            load_task("logging_task", secret_key="k")

    def test_silent_on_error_accepted(self):
        class Silent(ScheduleTaskBase):
            name = "silent_task"
            schedule = ScheduleSpec.cron("0 */5 * * * *")
            on_error = ON_ERROR_SILENT

        register_task(Silent)
        assert load_task("silent_task").on_error == ON_ERROR_SILENT


# ---------------------------------------------------------------------------
# 生命周期与执行骨架
# ---------------------------------------------------------------------------
class TestLifecycle:
    def test_execute_result_passthrough(self):
        task = LoggingTask()
        ok, result = run_task_once(task)
        assert ok is True and result == "done"
        assert task.calls == ["setup", "execute", "teardown"]  # teardown 无论成败都被调用

    def test_execute_none_means_skip(self):
        task = LoggingTask()
        task.result = None
        ok, result = run_task_once(task)
        assert ok is True and result is None  # None = 静默跳过，由 JobRunner 不产出

    def test_setup_failure_propagates_but_teardown_runs(self):
        task = LoggingTask()

        def boom():
            raise RuntimeError("setup failed")

        task.setup = boom
        with pytest.raises(RuntimeError, match="setup failed"):
            run_task_once(task)
        assert task.calls == ["teardown"]  # execute 未跑，teardown 已执行

    def test_execute_failure_teardown_still_runs(self):
        task = LoggingTask()

        def boom():
            raise RuntimeError("execute failed")

        task.execute = boom
        with pytest.raises(RuntimeError, match="execute failed"):
            run_task_once(task)
        assert task.calls == ["setup", "teardown"]

    def test_base_execute_not_implemented(self):
        """未实现 execute 的最小子类：NotImplementedError 上抛，teardown 仍执行。"""

        class Minimal(ScheduleTaskBase):
            name = "minimal"
            schedule = ScheduleSpec.interval(seconds=1)

        task = Minimal()
        with pytest.raises(NotImplementedError, match="必须实现 execute"):
            run_task_once(task)

    def test_as_spec_view(self):
        task = LoggingTask(timeout=7.5)
        spec = task.as_spec()
        assert spec["name"] == "logging_task" and spec["timeout"] == 7.5
        assert spec["on_error"] == ON_ERROR_NOTIFY
        assert spec["schedule"] == {"kind": "interval", "kwargs": {"seconds": 60}}


# ---------------------------------------------------------------------------
# 登记表巡检
# ---------------------------------------------------------------------------
class TestDescribeRegistry:
    def test_sorted_view(self):
        register_task(LoggingTask)

        class Alpha(ScheduleTaskBase):
            name = "alpha_task"
            schedule = ScheduleSpec.once(999)

        register_task(Alpha)
        names = [item["name"] for item in describe_registry()]
        assert names == ["alpha_task", "logging_task"]
        assert describe_registry()[0]["schedule"] == {"kind": "once", "kwargs": {"at": 999}}
