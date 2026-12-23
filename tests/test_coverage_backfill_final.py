"""v0.7.9 覆盖率收尾：core / pai / bot_cli / reply_guard / bridge / scheduler 边缘分支。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent import core, pai
from vxbot.bot_cli import cmd_compaction_stats
from vxbot.capabilities.reply_guard._capability import ReplyGuard
from vxbot.im.wecom.bridge import StreamSession, WeComBridge
from vxbot.plugins import scheduler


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
    def test_bot_cli_bad_stats_file(self, tmp_path: Path, capsys):
        (tmp_path / "compaction_stats.json").write_text("{bad", encoding="utf-8")
        args = SimpleNamespace(workspace=str(tmp_path), state_dir=str(tmp_path))
        assert cmd_compaction_stats(args) == 0
        assert "暂无旧版压缩统计" in capsys.readouterr().out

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

    def test_notify_and_store_in_loop(self):
        bus = SimpleNamespace(published=[], publish=None)
        store = SimpleNamespace(saved=[], deleted=[])

        async def _publish(env):
            bus.published.append(env)

        def _save_job(d):
            store.saved.append(d)

        def _delete_job(jid):
            store.deleted.append(jid)

        bus.publish = _publish
        store.save_job = _save_job
        store.delete_job = _delete_job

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
        calls = {"n": 0}

        async def _execute(_job):
            calls["n"] += 1
            if calls["n"] == 2:
                asyncio.current_task().cancel()
            raise RuntimeError("boom")

        fake = SimpleNamespace(
            tick=0,
            jobs={"j1": j_once, "j2": j_cron},
            bus=bus,
            store=store,
            output_limit=200,
            _due=lambda _j, _now: True,
            execute=_execute,
        )

        async def _run():
            t = asyncio.create_task(scheduler.SchedulerPlugin._loop(fake))
            with pytest.raises(asyncio.CancelledError):
                await t

        asyncio.run(_run())
        assert len(bus.published) == 2
        assert store.deleted == ["j1"]
        assert len(store.saved) == 1
