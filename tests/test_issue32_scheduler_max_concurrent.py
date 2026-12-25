"""issue #32：max_concurrent 真正生效——并发派发 + 信号量限流。

修复前 _loop 串行 await execute（无界，单任务跑满 timeout 会推迟同 tick 其余任务），
修复后 _dispatch 用 create_task 并发派发，asyncio.Semaphore(max_concurrent) 限流；
排队等待信号量的任务可被 cancel，once 任务派发即计次防重复触发。
"""

from __future__ import annotations

import asyncio
import time

from vxbot.bus import EventBus
from vxbot.plugins.scheduler import SchedulerPlugin


def make_script(tmp_path, name="job.py"):
    p = tmp_path / name
    p.write_text("print('ok')", encoding="utf-8")
    return str(p)


def make_plugin(tmp_path, max_concurrent=1, tick=0.01):
    bus = EventBus()
    plugin = SchedulerPlugin(bus, tick=tick, workdir=tmp_path, max_concurrent=max_concurrent)
    return bus, plugin


async def _run_to_completion(plugin, n, poll_s=5.0):
    """启动调度循环并等待 n 个任务执行完毕（以 run_count 计），返回峰值并发。"""
    peak = 0
    cur = 0

    async def exec_probe(job):
        nonlocal cur, peak
        cur += 1
        peak = max(peak, cur)
        await asyncio.sleep(0.05)  # 拉长执行窗口，放大并发差异
        cur -= 1

    plugin.execute = exec_probe
    await plugin.start()
    deadline = time.monotonic() + poll_s
    while time.monotonic() < deadline:
        if all(j.run_count >= 1 for j in plugin.jobs.values()) or not plugin.jobs:
            await asyncio.sleep(0.02)  # 让派发任务真正进入执行窗口
            await plugin.stop()
            return peak
        await asyncio.sleep(0.01)
    await plugin.stop()
    raise AssertionError(f"任务未在 {poll_s}s 内全部执行完毕")


def test_max_concurrent_1_peaks_at_one(tmp_path):
    """max_concurrent=1：3 个同时到期的任务实测峰值并发 = 1。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path, max_concurrent=1)
        for i in range(3):
            plugin.create("once", f"j{i}", make_script(tmp_path, f"j{i}.py"), {"at": time.time() - 1})
        peak = await _run_to_completion(plugin, 3)
        assert peak == 1

    asyncio.run(scenario())


def test_max_concurrent_2_never_exceeds_two(tmp_path):
    """max_concurrent=2：3 个同时到期的任务实测峰值并发 <= 2（应为 2）。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path, max_concurrent=2)
        for i in range(3):
            plugin.create("once", f"j{i}", make_script(tmp_path, f"j{i}.py"), {"at": time.time() - 1})
        peak = await _run_to_completion(plugin, 3)
        assert peak <= 2
        assert peak == 2  # 3 个任务 2 个许可：必有重叠窗口

    asyncio.run(scenario())


def test_queued_task_is_cancellable(tmp_path):
    """排队等待信号量的任务可被 cancel，不占用执行窗口。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path, max_concurrent=1)
        holder, _ = plugin.create("once", "holder", make_script(tmp_path, "h.py"), {"at": time.time() - 1})
        queued, _ = plugin.create("once", "queued", make_script(tmp_path, "q.py"), {"at": time.time() - 1})

        executed: list[str] = []

        async def slow_exec(job):
            executed.append(job.id)
            await asyncio.sleep(0.3)

        plugin.execute = slow_exec
        await plugin.start()
        for _ in range(100):
            if queued.run_count >= 1:
                break
            await asyncio.sleep(0.01)
        # holder 占住信号量期间，queued 已派发但仍在排队 → cancel 它
        tasks = [t for t in plugin._inflight if not t.done()]
        assert len(tasks) >= 2  # holder 执行中 + queued 排队中
        target = next(t for t in tasks if t.get_name() == f"sched-{queued.id}")
        target.cancel()
        await asyncio.sleep(0.5)
        await plugin.stop()
        assert holder.id in executed  # holder 正常执行
        assert queued.id not in executed  # queued 被取消，未执行

    asyncio.run(scenario())


def test_once_dispatch_counts_immediately_no_redispatch(tmp_path):
    """once 任务派发即计次并移出 jobs：排队等待期间下一 tick 不会重复派发。"""

    async def scenario():
        bus, plugin = make_plugin(tmp_path, max_concurrent=1, tick=0.01)

        calls = 0

        async def slow_exec(job):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.2)

        plugin.execute = slow_exec
        job, _ = plugin.create("once", "solo", make_script(tmp_path), {"at": time.time() - 1})
        await plugin.start()
        for _ in range(100):
            if job.run_count >= 1:
                break
            await asyncio.sleep(0.01)
        assert job.id not in plugin.jobs  # 派发时立即移出
        await asyncio.sleep(0.15)  # 任务还在执行窗口内，跨过多个 tick
        await plugin.stop()
        assert calls == 1 and job.run_count == 1  # 未被重复派发

    asyncio.run(scenario())
