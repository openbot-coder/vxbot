"""测试用：替代已删除的 SchedulerPlugin（gateway 脚本调度）。"""

from __future__ import annotations

import asyncio
from typing import Any

from vxbot.bus import EventBus
from vxbot.gateway.script_schedule import (
    GatewayScriptJobRunner,
    GatewayScriptJobScheduler,
    ScheduleJob,
    ScheduleJobRegistry,
    _bind_registry,
)


class SchedulerHarness:
    """registry + tick 调度 + runner 执行，接口与旧 SchedulerPlugin 测试兼容。"""

    def __init__(self, bus: EventBus, tmp_path, *, store=None, tick: float = 0.01, **runner_kw: Any):
        self.bus = bus
        self.tick = tick
        self.registry = ScheduleJobRegistry(workdir=tmp_path, store=store)
        self.runner = GatewayScriptJobRunner(bus, self.registry, **runner_kw)
        self.scheduler = GatewayScriptJobScheduler(bus, self.registry)
        _bind_registry(self.registry)
        self.jobs = self.registry.jobs
        self._task: asyncio.Task[Any] | None = None
        self._inflight: set[asyncio.Task[Any]] = set()

    def create(self, *args, **kwargs):
        return self.registry.create(*args, **kwargs)

    def cancel(self, **kwargs):
        return self.registry.cancel(**kwargs)

    def list_jobs(self):
        return self.registry.list_jobs()

    def load_jobs(self, records):
        for rec in records:
            try:
                job = ScheduleJob.from_dict(rec)
            except Exception:
                continue
            self.registry.jobs[job.id] = job

    def _due(self, job, now_ts: float) -> bool:
        return self.registry.due(job, now_ts)

    async def execute(self, job):
        for env in await self.runner.execute_job(job):
            await self.bus.publish(env)

    async def start(self):
        await self.scheduler.start()
        self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        for t in list(self._inflight):
            t.cancel()
        if self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)
        self._inflight.clear()

    async def _loop(self):
        while True:
            await asyncio.sleep(self.tick)
            fired = self.scheduler.handle(None)
            for env in fired:
                job_id = ""
                if isinstance(getattr(env, "payload", None), dict):
                    job_id = str(env.payload.get("job", {}).get("id", "") or "")
                task = asyncio.get_running_loop().create_task(self._run_fired(env))
                if job_id:
                    task.set_name(f"sched-{job_id}")
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)

    async def _run_fired(self, env):
        outs = await self.runner.handle(env)
        for out in outs:
            await self.bus.publish(out)
