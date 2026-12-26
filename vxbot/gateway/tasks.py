"""ScheduleTaskBase：定时任务基类与显式登记制（issue #53 决策 6）。

- 基类字段：name / schedule（ScheduleSpec：once/interval/cron 三形态，复用
  现有 SchedulerPlugin 语义）/ timeout / on_error；
- 生命周期：setup() -> execute() -> teardown()；execute 返回 None = 静默跳过
  （不产出信封），返回非 None 由 JobRunner（P0 第三块）装信封分派；
- **显式登记制**：任务必须用 @register_task 装饰器登记，不自动扫描模块；
  未登记（不在 REGISTRY）或未继承基类的类一律拒载，杜绝任意脚本混入调度；
- 存量迁移口径（worker-chen 运维约束）：仅 vxbot 内部登记制任务迁入基类，
  框架级定时任务（gitea-vxbot-issue-notify 等）不纳入。

JobRunner 侧职责（下轮实现）：判重锁 -> 按 timeout 包 wait_for 执行 ->
失败按 on_error 分派（notify 发 outbound 告警 / silent 静默）-> 连续失败
升级告警。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

KIND_ONCE = "once"
KIND_INTERVAL = "interval"
KIND_CRON = "cron"
KINDS = (KIND_ONCE, KIND_INTERVAL, KIND_CRON)

ON_ERROR_NOTIFY = "notify"  # 失败发 outbound 告警
ON_ERROR_SILENT = "silent"  # 失败静默（仅落日志）
ON_ERROR_CHOICES = (ON_ERROR_NOTIFY, ON_ERROR_SILENT)

REGISTRY: dict[str, type["ScheduleTaskBase"]] = {}


@dataclass(frozen=True)
class ScheduleSpec:
    """调度规格：once / interval / cron 三选一（语义与 SchedulerPlugin 对齐）。"""

    kind: str
    at: int | None = None  # once：Unix 时间戳（正整数）
    seconds: float | None = None  # interval：间隔秒数（正数）
    expr: str = ""  # cron：6 字段表达式「秒 分 时 日 月 周」

    def validate(self) -> str | None:
        """校验规格合法性：返回 None 表示通过，否则返回拒绝原因。"""
        if self.kind not in KINDS:
            return f"kind 非法（{self.kind!r}，应为 {KINDS}）"
        if self.kind == KIND_ONCE:
            if not isinstance(self.at, int) or isinstance(self.at, bool) or self.at <= 0:
                return "once 任务需要正整数 at（Unix 时间戳）"
        elif self.kind == KIND_INTERVAL:
            if not isinstance(self.seconds, (int, float)) or isinstance(self.seconds, bool) or self.seconds <= 0:
                return "interval 任务需要正数 seconds"
        else:
            if not (isinstance(self.expr, str) and self.expr.strip()):
                return "cron 任务需要非空 expr（秒 分 时 日 月 周）"
        return None

    @classmethod
    def once(cls, at: int) -> "ScheduleSpec":
        return cls(kind=KIND_ONCE, at=at)

    @classmethod
    def interval(cls, seconds: float) -> "ScheduleSpec":
        return cls(kind=KIND_INTERVAL, seconds=seconds)

    @classmethod
    def cron(cls, expr: str) -> "ScheduleSpec":
        return cls(kind=KIND_CRON, expr=expr)

    def to_kwargs(self) -> dict[str, Any]:
        """转 SchedulerPlugin 注册形态：{"kind": ..., "kwargs": {...}}。"""
        if self.kind == KIND_ONCE:
            return {"kind": KIND_ONCE, "kwargs": {"at": self.at}}
        if self.kind == KIND_INTERVAL:
            return {"kind": KIND_INTERVAL, "kwargs": {"seconds": self.seconds}}
        return {"kind": KIND_CRON, "kwargs": {"expr": self.expr}}


def validate_task_class(cls: type) -> str | None:
    """任务类静态校验（登记与加载共用）：返回 None 通过，否则拒绝原因。"""
    if not (isinstance(cls, type) and issubclass(cls, ScheduleTaskBase)):
        return "任务类必须继承 ScheduleTaskBase（未继承拒载）"
    if not isinstance(getattr(cls, "name", None), str) or not cls.name.strip():
        return "任务缺少非空 name"
    schedule = getattr(cls, "schedule", None)
    if not isinstance(schedule, ScheduleSpec):
        return "任务缺少 ScheduleSpec 形态的 schedule"
    reason = schedule.validate()
    if reason:
        return f"schedule 非法：{reason}"
    if getattr(cls, "on_error", ON_ERROR_NOTIFY) not in ON_ERROR_CHOICES:
        return f"on_error 非法（{getattr(cls, 'on_error', None)!r}，应为 {ON_ERROR_CHOICES}）"
    timeout = getattr(cls, "timeout", 300.0)
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
        return "timeout 必须为正数秒"
    return None


class ScheduleTaskBase:
    """定时任务基类（决策 6）：子类实现 execute，经 @register_task 显式登记。"""

    name: str = ""
    schedule: ScheduleSpec = ScheduleSpec(kind=KIND_INTERVAL, seconds=3600.0)
    timeout: float = 300.0
    on_error: str = ON_ERROR_NOTIFY

    def __init__(self, **options: Any) -> None:
        """登记加载时可传入 options 覆盖实例属性（密钥等不入类定义）。"""
        for key, value in options.items():
            if not hasattr(self, key):
                raise AttributeError(f"任务 {self.name or type(self).__name__} 无属性 {key!r}，禁止注入")
            setattr(self, key, value)

    def setup(self) -> None:
        """执行前准备（可选覆盖）；抛异常则本轮任务失败按 on_error 处理。"""

    def execute(self) -> Any:
        """任务主体：返回 None = 静默跳过（不产出）；非 None 由 JobRunner 分派。"""
        raise NotImplementedError("任务必须实现 execute()")

    def teardown(self) -> None:
        """执行后清理（可选覆盖；无论成败都会调用）。"""

    def as_spec(self) -> dict[str, Any]:
        """任务描述（巡检/登记视图）。"""
        return {
            "name": self.name,
            "schedule": self.schedule.to_kwargs(),
            "timeout": self.timeout,
            "on_error": self.on_error,
        }


def register_task(cls: type[ScheduleTaskBase]) -> type[ScheduleTaskBase]:
    """显式登记装饰器：校验通过后写入 REGISTRY（重名拒绝，fail-closed）。"""
    reason = validate_task_class(cls)
    if reason:
        raise ValueError(f"任务登记被拒绝：{cls.__name__} -> {reason}")
    if cls.name in REGISTRY:
        raise ValueError(f"任务重名，登记被拒绝：{cls.name}")
    REGISTRY[cls.name] = cls
    logger.info(f"定时任务已登记：{cls.name}（{cls.schedule.to_kwargs()}）")
    return cls


def load_task(name: str, **options: Any) -> ScheduleTaskBase:
    """按登记名实例化任务：未登记/未继承/校验失败一律拒载（显式登记制）。"""
    cls = REGISTRY.get(name)
    if cls is None:
        raise ValueError(f"任务未登记，拒载：{name!r}（显式登记制，须 @register_task）")
    reason = validate_task_class(cls)
    if reason:
        raise ValueError(f"任务加载被拒绝：{name!r} -> {reason}")
    return cls(**options)


def describe_registry() -> list[dict[str, Any]]:
    """登记表巡检视图（按 name 排序）。"""
    out: list[dict[str, Any]] = []
    for name in sorted(REGISTRY):
        cls = REGISTRY[name]
        out.append(
            {"name": name, "schedule": cls.schedule.to_kwargs(), "on_error": cls.on_error, "timeout": cls.timeout}
        )
    return out


def _reset_registry_for_tests() -> None:  # pragma: no cover - 仅测试夹具使用
    REGISTRY.clear()


def run_task_once(task: ScheduleTaskBase) -> tuple[bool, Any]:
    """单次执行骨架：setup -> execute -> teardown，供 JobRunner 复用。

    返回 (success, result)；execute 返回 None 透传为 (True, None)（静默跳过）。
    teardown 无论 setup/execute 成败都被调用（finally 保证）；本函数不做
    timeout 与 on_error 分派（JobRunner 职责），setup/execute 异常向上抛。
    """
    try:
        task.setup()
        result = task.execute()
    finally:
        task.teardown()
    return True, result
