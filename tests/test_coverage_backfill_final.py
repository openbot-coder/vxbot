"""v0.7.9 覆盖率收尾：core / pai / bot_cli / reply_guard / bridge / scheduler 边缘分支。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel
from scheduler_harness import SchedulerHarness

from vxbot.agent import core, pai
from vxbot.bus import EventBus
from vxbot.capabilities.reply_guard._capability import ReplyGuard
from vxbot.gateway import script_schedule as scheduler
from vxbot.im.wecom.bridge import StreamSession, WeComBridge


class TestCore:
    def test_save_captured_with_prior_usage(self):
        seen: list[object] = []

        async def _save(_conv, scope):
            assert scope == "s"

        conv = SimpleNamespace(messages=[object()], usage=SimpleNamespace(incr=seen.append))
        captured = SimpleNamespace(conversation=conv)
        asyncio.run(core._save_captured(SimpleNamespace(save=_save), captured, "s", prior_usage="U"))
        assert seen == ["U"]


class TestPai:
    def test_read_lessons_brief_edges(self, tmp_path: Path):
        p = tmp_path / "rsi-lessons.jsonl"
        p.write_text(
            '{bad}\n{"lesson":""}\n{"lesson":"L","ts":"not-a-float"}\n{"lesson":"有效教训","ts":1700000000}\n',
            encoding="utf-8",
        )
        out = pai._read_lessons_brief(p, limit=10)
        assert "有效教训" in out and "RSI 近期教训" in out
        empty = tmp_path / "empty.jsonl"
        empty.write_text("{bad}\n", encoding="utf-8")
        assert pai._read_lessons_brief(empty) == ""

    def test_read_file_key_edges(self):
        assert pai.read_file_key(ToolCallPart(tool_name="bash", args={"cmd": "x"}, tool_call_id="t")) is None
        assert pai.read_file_key(ToolCallPart(tool_name="read_file", args={"path": "a.py"}, tool_call_id="t")) == "a.py"
        assert (
            pai.read_file_key(ToolCallPart(tool_name="read_file", args='{"path": "b.py"}', tool_call_id="t")) == "b.py"
        )
        assert pai.read_file_key(ToolCallPart(tool_name="read_file", args="{bad", tool_call_id="t")) is None
        assert pai.read_file_key(ToolCallPart(tool_name="read_file", args={"other": 1}, tool_call_id="t")) is None
        bad = SimpleNamespace(
            tool_name="read_file",
            args_as_dict=lambda: (_ for _ in ()).throw(ValueError("bad args")),
        )
        assert pai.read_file_key(bad) is None

    def test_compact_tool_failure_does_not_crash(self, monkeypatch: pytest.MonkeyPatch):
        cfg = SimpleNamespace(
            context_window=128000,
            compaction_fraction=0.85,
            compaction_target_fraction=0.35,
            compaction_summary=True,
            max_import_rounds=100,
            min_keep_rounds=50,
            tool_mode="native",
            state_dir="/tmp",
            workdir="/tmp",
            agent_shell="auto",
            bash_timeout=60,
            output_limit=8000,
            api_key="x",
            max_steps=5,
            provider_name="openai",
            model="fast",
            base_url=None,
            temperature=0,
        )
        agent = pai.build_agent(cfg, model=FunctionModel(lambda _m, _i: None))
        tool = agent._function_toolset.tools["compact"]

        async def _boom(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(pai, "compact_now", _boom)
        ctx = SimpleNamespace(
            messages=[],
            model=None,
            deps=SimpleNamespace(on_progress=None, step=0),
            usage=None,
        )
        out = asyncio.run(tool.function(ctx, focus=""))
        assert out.startswith("压缩失败：RuntimeError")


class TestMiscEdges:
    def test_reply_guard_notify_callback(self):
        seen: list[dict] = []
        ReplyGuard._notify(lambda ev: seen.append(ev), k=1)
        assert seen == [{"k": 1}]

    def test_bridge_empty_delta_and_inflight_flush(self):
        async def _run():
            b = object.__new__(WeComBridge)
            sent: list[StreamSession] = []
            b._now = lambda: 0.0
            b._start_progress_send = lambda s: sent.append(s)
            s = StreamSession(None, "s1", 0.0)
            b._on_answer_delta(s, "")
            assert s.answer_started is False

            inflight = asyncio.get_running_loop().create_task(asyncio.sleep(10))
            s.progress_task = inflight
            s.answer_buffer = "abc"
            b._flush_answer(s)
            assert sent == []
            inflight.cancel()
            await asyncio.gather(inflight, return_exceptions=True)

        asyncio.run(_run())


class TestSchedulerLoopEdges:
    def test_resolve_target_fallback(self):
        assert scheduler.resolve_target(None, "session:single") == "wecom"

    def test_notify_and_store_in_run_one(self, tmp_path):
        """issue #32 重构：notify/store 收尾从 _loop 移入 _run_one，语义保持
        （on_error=notify 发布、once delete、非 once save）。"""

        async def scenario():
            bus = EventBus()
            plugin = SchedulerHarness(bus, tmp_path)
            saved: list[dict] = []
            deleted: list[str] = []
            published: list[object] = []
            store = SimpleNamespace(
                save_job=lambda d: saved.append(d),
                delete_job=lambda jid: deleted.append(jid),
            )
            plugin.registry.store = store

            async def _publish(env):
                published.append(env)

            bus.publish = _publish

            j_once = scheduler.ScheduleJob(
                id="j1",
                name="任务一",
                kind="once",
                kwargs={"at": 0},
                py_script_path="x.py",
                on_error="notify",
                target="session:single",
                remark="备注",
            )
            j_cron = scheduler.ScheduleJob(
                id="j2",
                name="任务二",
                kind="cron",
                kwargs={"expr": "* * * * *"},
                py_script_path="x.py",
                on_error="notify",
            )

            async def boom(_job):
                raise RuntimeError("boom")

            from vxbot.gateway.contract import GatewayEnvelope
            from vxbot.gateway.script_schedule import KIND_SCRIPT_JOB, TOPIC_SCHEDULE_FIRED

            plugin.runner.execute_job = boom
            plugin.registry.jobs[j_once.id] = j_once
            plugin.registry.jobs[j_cron.id] = j_cron

            async def fire(job):
                plugin.registry.mark_dispatched(job, time.time())
                env = GatewayEnvelope(
                    topic=TOPIC_SCHEDULE_FIRED,
                    payload={"kind": KIND_SCRIPT_JOB, "job": job.to_dict()},
                    source="test",
                    correlation_id=job.id,
                )
                for out in await plugin.runner.handle(env):
                    await bus.publish(out)

            await fire(j_once)
            await fire(j_cron)
            assert len(published) == 4  # 每任务：outbound.notify + scheduled_job.executed
            assert deleted == ["j1"]
            assert len(saved) == 1

        asyncio.run(scenario())
