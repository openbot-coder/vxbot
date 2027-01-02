"""Agent 脚本定时任务（schedule_job 工具）：gateway 插件形态。

- GatewayScriptJobScheduler（eventsource）：监听 gateway.tick，从 ScheduleJobRegistry
  检查到期任务，发布 schedule.fired（kind=script_job）。
- GatewayScriptJobRunner（transducer）：执行脚本，notify → outbound.notify；
  prompt/steer → 再发 schedule.fired 交 AgentRunner。
- ScheduleJobRegistry：内存 + events.db schedules 表，供工具层 create/cancel/list。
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
from uuid import uuid4

from ..bus import EventBus
from ..util import redact_secrets
from .contract import ROLE_EVENTSOURCE, GatewayEnvelope, GatewayPlugin

TOPIC_GATEWAY_TICK = "gateway.tick"
TOPIC_SCHEDULE_FIRED = "schedule.fired"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"

logger = logging.getLogger(__name__)

JOB_KINDS = ("once", "interval", "cron")
MODES = ("prompt", "notify", "steer")
ERROR_MODES = ("silent", "notify")
CRON_FIELDS = 6
KIND_SCRIPT_JOB = "script_job"
TOPIC_SCHEDULE_EXECUTED = "scheduled_job.executed"

_current_registry: ScheduleJobRegistry | None = None


def get_schedule_registry() -> ScheduleJobRegistry | None:
    """工具层访问当前进程的脚本任务注册表（serve 装配后可用）。"""
    return _current_registry


def new_job_id() -> str:
    return uuid4().hex[:12]


def resolve_target(bus: EventBus | None, target: str) -> str:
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


def outbound_chatid(bus: EventBus | None, target: str) -> str:
    """outbound.notify 用的 chatid（从 scope / wecom: 前缀剥离）。"""
    routed = resolve_target(bus, target)
    if ":" in routed:
        return routed.split(":", 1)[1]
    return routed


def _cron_field_matches(field: str, value: int, maximum: int) -> bool:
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
    parts = expr.split()
    if len(parts) != CRON_FIELDS:
        return False
    weekday = (now.weekday() + 1) % 7 or 7
    values = (now.second, now.minute, now.hour, now.day, now.month, weekday)
    limits = (59, 59, 23, 31, 12, 7)
    if not all(_cron_field_matches(f, v, mx) for f, v, mx in zip(parts, values, limits)):
        return False
    day_match = _cron_field_matches(parts[3], now.day, 31)
    week_match = _cron_field_matches(parts[5], weekday, 7)
    return day_match or week_match


def validate_kwargs(kind: str, kwargs: dict[str, Any]) -> str | None:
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
    def from_dict(cls, data: dict[str, Any]) -> ScheduleJob:
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


class ScheduleJobRegistry:
    """脚本定时任务注册表（工具 CRUD + 调度器读）。"""

    def __init__(self, *, workdir: Path, store: Any = None) -> None:
        self.workdir = Path(workdir).resolve()
        self.store = store
        self.jobs: dict[str, ScheduleJob] = {}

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
        for job_id, job in list(self.jobs.items()):
            if (id and job_id == id) or (name and job.name == name):
                del self.jobs[job_id]
                if self.store is not None:
                    self.store.delete_job(job_id)
                return True
        return False

    def list_jobs(self) -> list[ScheduleJob]:
        return list(self.jobs.values())

    def restore_from_store(self) -> None:
        if self.store is None or self.jobs:
            return
        now = time.time()
        restored = dropped = 0
        try:
            records = self.store.load_jobs()
        except Exception as exc:
            logger.error(f"定时任务恢复失败：{type(exc).__name__}: {exc}")
            return
        for rec in records:
            try:
                job = ScheduleJob.from_dict(rec)
            except Exception:
                continue
            if job.end_time is not None and job.end_time <= now:
                try:
                    self.store.delete_job(job.id)
                except Exception:
                    pass
                dropped += 1
                continue
            self.jobs[job.id] = job
            restored += 1
        if restored or dropped:
            logger.info(f"定时任务恢复：{restored} 条（过期丢弃 {dropped} 条）")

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

    @staticmethod
    def due(job: ScheduleJob, now_ts: float) -> bool:
        if not job.enabled:
            return False
        if job.start_time is not None and now_ts < job.start_time:
            return False
        if job.end_time is not None and now_ts >= job.end_time:
            return False
        if job.kind == "once":
            return now_ts >= float(job.kwargs.get("at", 0))
        if job.kind == "interval":
            return now_ts - job.last_run >= float(job.kwargs.get("seconds", 0))
        if job.kind == "cron":
            if cron_matches(str(job.kwargs.get("expr", "")), datetime.fromtimestamp(now_ts)):
                key = datetime.fromtimestamp(now_ts).replace(microsecond=0).timestamp()
                return key > job.last_run
        return False

    def mark_dispatched(self, job: ScheduleJob, now_ts: float) -> None:
        job.last_run = now_ts
        job.run_count += 1
        if job.kind == "once":
            self.jobs.pop(job.id, None)


def _bind_registry(registry: ScheduleJobRegistry) -> None:
    global _current_registry
    _current_registry = registry


class GatewayScriptJobScheduler(GatewayPlugin):
    """脚本任务触发源：gateway.tick → schedule.fired（kind=script_job）。"""

    name = "gateway.script_scheduler"
    role = ROLE_EVENTSOURCE
    listen = (TOPIC_GATEWAY_TICK,)
    allowed_publish = (TOPIC_SCHEDULE_FIRED,)

    def __init__(self, bus: EventBus, registry: ScheduleJobRegistry) -> None:
        super().__init__(bus)
        self.registry = registry

    async def start(self) -> None:
        self.registry.restore_from_store()

    def handle(self, envelope: Any) -> list[GatewayEnvelope]:  # noqa: A003
        now_ts = time.time()
        out: list[GatewayEnvelope] = []
        for job in list(self.registry.jobs.values()):
            if not self.registry.due(job, now_ts):
                continue
            self.registry.mark_dispatched(job, now_ts)
            out.append(
                GatewayEnvelope(
                    topic=TOPIC_SCHEDULE_FIRED,
                    payload={"kind": KIND_SCRIPT_JOB, "job": job.to_dict()},
                    source=self.name,
                    correlation_id=job.id,
                    scope=job.target,
                    event_kind="schedule.fired",
                )
            )
        return out


class GatewayScriptJobRunner(GatewayPlugin):
    """脚本任务执行器：schedule.fired（script_job）→ 脚本 / notify / AgentRunner。"""

    name = "gateway.script_jobrunner"
    role = "transducer"
    listen = (TOPIC_SCHEDULE_FIRED,)
    allowed_publish = (TOPIC_SCHEDULE_FIRED, TOPIC_OUTBOUND_NOTIFY, TOPIC_SCHEDULE_EXECUTED)

    def __init__(
        self,
        bus: EventBus,
        registry: ScheduleJobRegistry,
        *,
        output_limit: int = 8000,
        script_timeout: float = 120.0,
        max_concurrent: int = 2,
        runtime_token: str = "",
    ) -> None:
        super().__init__(bus)
        self.registry = registry
        self.output_limit = output_limit
        self.script_timeout = script_timeout
        self.max_concurrent = max(1, max_concurrent)
        self.runtime_token = runtime_token
        self._sem = asyncio.Semaphore(self.max_concurrent)

    async def handle(self, envelope: Any) -> list[GatewayEnvelope]:  # noqa: A003
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        if payload.get("kind") != KIND_SCRIPT_JOB:
            return []
        job_data = payload.get("job")
        if not isinstance(job_data, dict):
            return []
        try:
            job = ScheduleJob.from_dict(job_data)
        except Exception:
            return []
        async with self._sem:
            try:
                return await self.execute_job(job)
            except Exception as exc:
                logger.error(f"定时任务执行异常（{job.id}/{job.name}）：{exc}", exc_info=True)
                out: list[GatewayEnvelope] = []
                if job.on_error == "notify":
                    out.append(self._failure_notify(job, f"{type(exc).__name__}: {exc}"))
                out.append(self._audit_envelope(job, -1, False, str(exc)))
                return out
            finally:
                self._persist_job(job)

    def _persist_job(self, job: ScheduleJob) -> None:
        if self.registry.store is None:
            return
        try:
            if job.kind == "once" and job.id not in self.registry.jobs:
                self.registry.store.delete_job(job.id)
            elif job.id in self.registry.jobs:
                self.registry.store.save_job(job.to_dict())
        except Exception:
            pass

    async def run_script(self, job: ScheduleJob) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            job.py_script_path,
            cwd=str(self.registry.workdir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "VXBOT_JOB_ID": job.id, "VXBOT_JOB_NAME": job.name, "VXBOT_JOB_TARGET": job.target},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=self.script_timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, "", f"脚本超时（{self.script_timeout}s）"
        return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    async def execute_job(self, job: ScheduleJob) -> list[GatewayEnvelope]:
        code, stdout, stderr = await self.run_script(job)
        out_text = redact_secrets(stdout).strip()
        used_llm = False
        envelopes: list[GatewayEnvelope] = []
        auth = {"token": self.runtime_token} if self.runtime_token else {}

        if out_text:
            if job.mode in ("prompt", "steer"):
                used_llm = True
                prompt = (
                    f"[定时任务触发] 任务名：{job.name}\n任务备注：{job.remark or '（无）'}\n"
                    f"脚本：{job.py_script_path}\n脚本输出（请据此完成任务并回复用户）：\n"
                    f"{out_text[: self.output_limit]}"
                )
                mode = job.mode
                target = job.target
                scope = target if mode == "steer" and target else f"scheduler:{job.id}"
                envelopes.append(
                    GatewayEnvelope(
                        topic=TOPIC_SCHEDULE_FIRED,
                        payload={
                            "mode": mode,
                            "prompt": prompt,
                            "task": prompt,
                            "job_id": job.id,
                            "target": outbound_chatid(self.bus, target),
                            "scope": scope,
                        },
                        source=self.name,
                        correlation_id=job.id,
                        scope=scope,
                        event_kind="schedule.fired",
                        auth=auth,
                    )
                )
            else:
                chatid = outbound_chatid(self.bus, job.target)
                envelopes.append(
                    GatewayEnvelope(
                        topic=TOPIC_OUTBOUND_NOTIFY,
                        payload={"text": out_text[: self.output_limit], "target": chatid, "chatid": chatid},
                        source=self.name,
                        correlation_id=job.id,
                        scope=job.target,
                        event_kind="outbound.notify",
                        auth=auth,
                    )
                )
        elif code != 0 and job.on_error == "notify":
            envelopes.append(self._failure_notify(job, f"退出码={code}\n{redact_secrets(stderr)[-500:]}"))

        envelopes.append(self._audit_envelope(job, code, used_llm, stderr))
        return envelopes

    def _failure_notify(self, job: ScheduleJob, detail: str) -> GatewayEnvelope:
        chatid = outbound_chatid(self.bus, job.target)
        text = f"[定时任务失败] {job.name}（{job.remark or job.id}）{detail}"[: self.output_limit]
        auth = {"token": self.runtime_token} if self.runtime_token else {}
        return GatewayEnvelope(
            topic=TOPIC_OUTBOUND_NOTIFY,
            payload={"text": text, "target": chatid, "chatid": chatid},
            source=self.name,
            correlation_id=job.id,
            scope=job.target,
            event_kind="outbound.notify",
            auth=auth,
        )

    def _audit_envelope(self, job: ScheduleJob, code: int, used_llm: bool, stderr: str) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_SCHEDULE_EXECUTED,
            payload={
                "job_id": job.id,
                "name": job.name,
                "exit_code": code,
                "used_llm": used_llm,
                "mode": job.mode,
                "stderr": redact_secrets(stderr)[-500:],
            },
            source=self.name,
            correlation_id=job.id,
            scope=job.target,
            event_kind=TOPIC_SCHEDULE_EXECUTED,
        )
