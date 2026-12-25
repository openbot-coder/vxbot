"""SchedulerPlugin：定时任务（once/interval/cron，cron 精确到秒）→ 运行 Python 脚本 → 按 mode 分派。

- type + kwargs：once={"at":ts}、interval={"seconds":n}、cron={"expr":"秒 分 时 日 月 周"}；
- mode=prompt：脚本 stdout 作为提示词交给 LLM（独立 scheduler:<job.id> 会话）；
- mode=steer：同 prompt 但把提示词注入 target 指定的既有会话（当前聊天 scope），agent 带上下文处理并回复；
- mode=notify：stdout 直接发给 target（不经模型）；
- on_error=silent/notify：脚本失败/超时是否推送错误摘要；
- start_time/end_time 有效期窗口（None 不限）；id 由系统生成；name 唯一；remark 审计；
- 任务持久化在 events.db 的 schedules 表（由 EventStore 提供），进程重启恢复；
- 每次执行写 status 事件 scheduled_job.executed，记录成功/失败、是否调用模型、耗时。
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..bus import BusPlugin, EventBus, EventEnvelope
from ..util import redact_secrets

logger = logging.getLogger(__name__)

JOB_KINDS = ("once", "interval", "cron")
MODES = ("prompt", "notify", "steer")
ERROR_MODES = ("silent", "notify")
CRON_FIELDS = 6  # 秒 分 时 日 月 周

# 模块级当前调度器：工具层（pai.py）通过它访问，避免改动 run_agent 签名
_current_scheduler: Any = None


def get_current_scheduler() -> Any:
    """返回当前进程中的 SchedulerPlugin（未启用时 None）。"""
    return _current_scheduler


def new_job_id() -> str:
    """系统生成 id：uuid4 前 12 位。"""
    import uuid

    return uuid.uuid4().hex[:12]


def resolve_target(bus: EventBus | None, target: str) -> str:
    """把任务 target 翻译成出站可路由的渠道 target。

    dispatcher 只认注册的渠道名/渠道前缀；而工具层创建任务时 target 往往是
    会话 scope（如 "session:chatid" / "session:single:userid"），前缀不在
    渠道表里会被静默丢弃。这里做归一：
    - 空 → "wecom"（wecom sender 无地址时兜底发 admin）；
    - 已是渠道名或「渠道:地址」→ 原样；
    - 会话 scope → 取末段作为 wecom 地址（群 chatid 或 userid）。
    """
    if not target:
        return "wecom"
    dispatcher = getattr(bus, "_plugins", {}).get("outbound_dispatcher") if bus is not None else None
    channels = getattr(dispatcher, "_channels", {}) or {}
    if target in channels:
        return target
    prefix, _, address = target.partition(":")
    if prefix in channels and address:
        return target
    last = target.rsplit(":", 1)[-1]
    if last and last not in channels and last not in ("single", "chat"):
        return f"wecom:{last}"
    return "wecom"


def _cron_field_matches(field: str, value: int, maximum: int) -> bool:
    """单字段匹配：* / 单值 / 逗号列表 / */N 步长；越界返回 False。"""
    if field == "*":
        return True
    if field.startswith("*/"):
        step = field[2:]
        if not step.isdigit() or int(step) <= 0:
            return False
        return value % int(step) == 0
    for part in field.split(","):
        if part.strip().isdigit() and int(part) == value:
            return True
    return False


def cron_matches(expr: str, now: datetime) -> bool:
    """6 字段 cron 匹配：秒 分 时 日 月 周（周 1=周一 ... 7=周日）。"""
    parts = expr.split()
    if len(parts) != CRON_FIELDS:
        return False
    # 日/周任一匹配即触发（标准 cron 语义）；周字段把 0/7 都视为周日
    weekday = (now.weekday() + 1) % 7 or 7
    values = (now.second, now.minute, now.hour, now.day, now.month, weekday)
    limits = (59, 59, 23, 31, 12, 7)
    if not all(_cron_field_matches(f, v, mx) for f, v, mx in zip(parts, values, limits)):
        return False
    day_match = _cron_field_matches(parts[3], now.day, 31)
    week_match = _cron_field_matches(parts[5], weekday, 7)
    return day_match or week_match


def validate_kwargs(kind: str, kwargs: dict[str, Any]) -> str | None:
    """校验 type 与 kwargs 匹配；返回错误文本或 None。"""
    if kind == "once":
        at = kwargs.get("at")
        if not isinstance(at, (int, float)) or at <= 0:
            return "once 任务需要 kwargs={'at': <正整数 Unix 时间戳>}"
    elif kind == "interval":
        seconds = kwargs.get("seconds")
        if not isinstance(seconds, (int, float)) or seconds <= 0:
            return "interval 任务需要 kwargs={'seconds': <正数秒数>}"
    elif kind == "cron":
        expr = str(kwargs.get("expr") or "")
        if len(expr.split()) != CRON_FIELDS:
            return "cron 需要 6 字段表达式：秒 分 时 日 月 周"
        if not cron_matches(expr, datetime(2020, 1, 1, 0, 0, 0)) and all(
            p == "*" or p.startswith("*/") for p in expr.split()
        ):
            return "cron 表达式字段无效"
    else:
        return f"未知任务类型：{kind}（应为 {'/'.join(JOB_KINDS)}）"
    return None


@dataclass
class ScheduleJob:
    id: str
    name: str
    kind: str
    kwargs: dict[str, Any]
    py_script_path: str
    mode: str = "prompt"
    on_error: str = "silent"
    remark: str = ""
    start_time: float | None = None
    end_time: float | None = None
    target: str = ""
    enabled: bool = True
    last_run: float = 0.0
    run_count: int = 0
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "kwargs": self.kwargs,
            "py_script_path": self.py_script_path,
            "mode": self.mode,
            "on_error": self.on_error,
            "remark": self.remark,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "target": self.target,
            "enabled": self.enabled,
            "last_run": self.last_run,
            "run_count": self.run_count,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduleJob":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


class SchedulerPlugin(BusPlugin):
    name = "scheduler"
    topics = ()

    def __init__(
        self,
        bus: EventBus,
        tick: float = 1.0,
        workdir: Path | None = None,
        output_limit: int = 8000,
        script_timeout: float = 120.0,
        max_concurrent: int = 2,
        store: Any = None,
        on_prompt: Any = None,
    ) -> None:
        super().__init__(bus)
        global _current_scheduler
        _current_scheduler = self
        self.tick = tick
        self.workdir = Path(workdir or ".").resolve()
        self.output_limit = output_limit
        self.script_timeout = script_timeout
        self.max_concurrent = max(1, max_concurrent)
        self.store = store  # EventStore，可选；提供时任务持久化
        self.on_prompt = on_prompt  # 回调(prompt, job) → 可选；prompt 模式调用模型
        self.jobs: dict[str, ScheduleJob] = {}
        self._task: asyncio.Task[Any] | None = None
        # issue #32：max_concurrent 真正生效——并发派发 + 信号量限流；
        # py3.13 的 Semaphore 不再绑定 loop，实例创建即可复用
        self._sem: asyncio.Semaphore = asyncio.Semaphore(self.max_concurrent)
        self._inflight: set[asyncio.Task[Any]] = set()

    # -- 任务管理 --------------------------------------------------------
    def create(
        self,
        kind: str,
        name: str,
        py_script_path: str,
        kwargs: dict[str, Any],
        mode: str = "prompt",
        on_error: str = "silent",
        remark: str = "",
        start_time: float | None = None,
        end_time: float | None = None,
        target: str = "",
    ) -> tuple[ScheduleJob | None, str]:
        """创建任务；返回 (job, error)。id 系统生成，name 唯一。"""
        if kind not in JOB_KINDS:
            return None, f"未知任务类型：{kind}"
        if mode not in MODES:
            return None, f"未知 mode：{mode}（应为 {'/'.join(MODES)}）"
        if on_error not in ERROR_MODES:
            return None, f"未知 on_error：{on_error}（应为 {'/'.join(ERROR_MODES)}）"
        err = validate_kwargs(kind, kwargs)
        if err:
            return None, err
        name = str(name or "").strip()
        if not name:
            return None, "name 不能为空"
        if any(j.name == name for j in self.jobs.values()):
            return None, f"任务名已存在：{name}"
        now = time.time()
        if end_time is not None and end_time <= now:
            return None, "end_time 必须晚于当前时间"
        if start_time is not None and end_time is not None and end_time <= start_time:
            return None, "end_time 必须晚于 start_time"
        path = self._resolve_script(py_script_path)
        if path is None:
            return None, f"脚本路径无效或越界：{py_script_path}"
        job = ScheduleJob(
            id=new_job_id(),
            name=name,
            kind=kind,
            kwargs=dict(kwargs),
            py_script_path=str(path),
            mode=mode,
            on_error=on_error,
            remark=str(remark or ""),
            start_time=start_time,
            end_time=end_time,
            target=str(target or ""),
        )
        self.jobs[job.id] = job
        if self.store is not None:
            self.store.save_job(job.to_dict())
        return job, ""

    def cancel(self, *, id: str = "", name: str = "") -> bool:
        """按 id 或 name 取消；返回是否取消成功。"""
        for job_id, job in list(self.jobs.items()):
            if (id and job_id == id) or (name and job.name == name):
                del self.jobs[job_id]
                if self.store is not None:
                    self.store.delete_job(job_id)
                return True
        return False

    def list_jobs(self) -> list[ScheduleJob]:
        return list(self.jobs.values())

    def load_jobs(self, records: list[dict[str, Any]]) -> None:
        """从持久化记录恢复任务（跳过损坏记录）。"""
        for rec in records:
            try:
                job = ScheduleJob.from_dict(rec)
            except Exception:  # pragma: no cover - 损坏记录跳过
                continue
            self.jobs[job.id] = job

    def _resolve_script(self, path: str) -> Path | None:
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = (self.workdir / p).resolve()
        else:
            p = p.resolve()
        try:
            p.relative_to(self.workdir)
        except ValueError:
            return None
        if p.suffix.lower() != ".py" or not p.is_file():
            return None
        return p

    # -- 生命周期 --------------------------------------------------------
    async def start(self) -> None:
        if self._task is None:
            self._restore()
            self._task = asyncio.create_task(self._loop())

    def _restore(self) -> None:
        """从持久层恢复任务；有效期已过（end_time）的丢弃并删除记录。

        没有这一步，进程重启后 schedules 表里的任务永远不会被调度——
        2026-12-16 生产事故：提醒任务重启后静默失效即由此导致。
        """
        if self.store is None or self.jobs:
            return
        now = time.time()
        restored = dropped = 0
        try:
            records = self.store.load_jobs()
        except Exception as exc:  # pragma: no cover - 恢复失败不影响新任务调度
            logger.error(f"定时任务恢复失败：{type(exc).__name__}: {exc}")
            return
        for rec in records:
            try:
                job = ScheduleJob.from_dict(rec)
            except Exception:  # pragma: no cover - 损坏记录跳过
                continue
            if job.end_time is not None and job.end_time <= now:
                try:
                    self.store.delete_job(job.id)
                except Exception:  # pragma: no cover
                    pass
                dropped += 1
                continue
            self.jobs[job.id] = job
            restored += 1
        if restored or dropped:
            logger.info(f"定时任务恢复：{restored} 条（过期丢弃 {dropped} 条）")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        # 已派发未完成的任务（含排队等待信号量的）一并取消
        for t in list(self._inflight):
            t.cancel()
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
        self._inflight.clear()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.tick)
            now_ts = time.time()
            for job in list(self.jobs.values()):
                if not job.enabled or not self._due(job, now_ts):
                    continue
                self._dispatch(job, now_ts)

    def _dispatch(self, job: ScheduleJob, now_ts: float) -> None:
        """到点即派发：create_task 后台执行，受 max_concurrent 信号量限流（issue #32）。

        立即更新 last_run/run_count 并移除 once 任务——排队等待信号量的任务
        不会在下一 tick 被重复派发；持久化在任务收尾时进行。
        """
        job.last_run = now_ts
        job.run_count += 1
        if job.kind == "once":
            self.jobs.pop(job.id, None)
        task = asyncio.get_running_loop().create_task(self._run_one(job, now_ts))
        task.set_name(f"sched-{job.id}")  # 便于日志/测试定位
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _run_one(self, job: ScheduleJob, now_ts: float) -> None:
        async with self._sem:
            try:
                await self.execute(job)
            except Exception as exc:  # noqa: BLE001 - 单任务异常绝不能杀死调度循环
                error = f"{type(exc).__name__}: {exc}"
                logger.error(f"定时任务执行异常（{job.id}/{job.name}）：{error}", exc_info=True)
                if job.on_error == "notify":
                    try:
                        await self.bus.publish(
                            EventEnvelope(
                                topic="outbound",
                                payload=f"[定时任务失败] {job.name}（{job.remark or job.id}）：{error}"[
                                    : self.output_limit
                                ],
                                source="scheduler",
                                target=resolve_target(self.bus, job.target),
                                correlation_id=job.id,
                            )
                        )
                    except Exception:  # pragma: no cover - 报警失败只能吞掉
                        pass
            if self.store is not None:
                try:
                    if job.kind == "once":
                        self.store.delete_job(job.id)
                    else:
                        self.store.save_job(job.to_dict())
                except Exception:  # pragma: no cover - 持久化失败不影响调度
                    pass

    def _due(self, job: ScheduleJob, now_ts: float) -> bool:
        if job.start_time is not None and now_ts < job.start_time:
            return False
        if job.end_time is not None and now_ts >= job.end_time:
            return False
        if job.kind == "once":
            return now_ts >= float(job.kwargs.get("at", 0))
        if job.kind == "interval":
            return now_ts - job.last_run >= float(job.kwargs.get("seconds", 0))
        if job.kind == "cron":
            if cron_matches(str(job.kwargs.get("expr", "")), datetime.now()):
                key = datetime.now().replace(microsecond=0).timestamp()
                return key > job.last_run
        return False

    # -- 执行 ------------------------------------------------------------
    async def run_script(self, job: ScheduleJob) -> tuple[int, str, str]:
        """运行脚本，返回 (exit_code, stdout, stderr)；超时/失败由调用方按 on_error 处理。"""
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            job.py_script_path,
            cwd=str(self.workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "VXBOT_JOB_ID": job.id, "VXBOT_JOB_NAME": job.name, "VXBOT_JOB_TARGET": job.target},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.script_timeout)
        except asyncio.TimeoutError:  # pragma: no cover - 超时分支由 on_error 覆盖
            proc.kill()
            await proc.wait()
            return -1, "", f"脚本超时（{self.script_timeout}s）"
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def execute(self, job: ScheduleJob) -> None:
        """执行一次任务：运行脚本 → 按 mode 分派 → 写审计事件。"""
        code, stdout, stderr = await self.run_script(job)
        out = redact_secrets(stdout).strip()
        used_llm = False
        if out:
            if job.mode in ("prompt", "steer"):
                used_llm = True
                prompt = (
                    f"[定时任务触发] 任务名：{job.name}\n任务备注：{job.remark or '（无）'}\n"
                    f"脚本：{job.py_script_path}\n脚本输出（请据此完成任务并回复用户）：\n{out[: self.output_limit]}"
                )
                if self.on_prompt is not None:
                    result = self.on_prompt(prompt, job)
                    if asyncio.iscoroutine(result):
                        await result
                else:
                    await self.bus.publish(
                        EventEnvelope(
                            topic="scheduled_job.prompt",
                            payload=out,
                            source="scheduler",
                            target=job.target,
                            scope=job.target,
                            correlation_id=job.id,
                        )
                    )
            else:
                await self.bus.publish(
                    EventEnvelope(
                        topic="outbound",
                        payload=out[: self.output_limit],
                        source="scheduler",
                        target=resolve_target(self.bus, job.target),
                        scope=job.target,
                        correlation_id=job.id,
                    )
                )
        elif code != 0 and job.on_error == "notify":
            summary = (
                f"[定时任务失败] {job.name}（{job.remark or job.id}）退出码={code}\n{redact_secrets(stderr)[-500:]}"
            )
            await self.bus.publish(
                EventEnvelope(
                    topic="outbound",
                    payload=summary,
                    source="scheduler",
                    target=resolve_target(self.bus, job.target),
                    scope=job.target,
                    correlation_id=job.id,
                )
            )
        await self._audit(job, code, used_llm, stderr)

    async def _audit(self, job: ScheduleJob, code: int, used_llm: bool, stderr: str) -> None:
        payload = {
            "job_id": job.id,
            "name": job.name,
            "exit_code": code,
            "used_llm": used_llm,
            "mode": job.mode,
            "stderr": redact_secrets(stderr)[-500:],
        }
        await self.bus.publish(
            EventEnvelope(
                topic="scheduled_job.executed",
                payload=payload,
                source="scheduler",
                target=job.target,
                scope=job.target,
                correlation_id=job.id,
            )
        )
