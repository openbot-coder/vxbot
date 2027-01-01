"""RSI 内核骨架测试：L0 门控 / Policy 红线 / 反思链 / 领域插件装载。

运行：python -m pytest tests/test_rsi_framework.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vxbot.rsi.checklist import load_domain_checklist, run_l0
from vxbot.rsi.domains import generic_fallback, load_all, load_domain
from vxbot.rsi.policy import PolicyRegistry, PolicyViolation
from vxbot.rsi.reflexion import (
    ReflexionEvent,
    append_lesson,
    parse_reflection,
    process_event,
    validate_reflection,
)

# ---------- L0 门控 ----------


class TestL0:
    def test_timeout_triggers(self):
        r = run_l0("内容", budget_seconds=600, elapsed_seconds=700)
        assert not r.passed and "超时" in r.failures[0]

    def test_within_budget_passes(self):
        r = run_l0("内容", budget_seconds=600, elapsed_seconds=500)
        assert r.passed

    def test_required_sections(self):
        r = run_l0("只有正文", required_sections=("持仓", "风险"))
        assert not r.passed
        assert len(r.failures) == 2
        r2 = run_l0("持仓：无。风险：低。", required_sections=("持仓", "风险"))
        assert r2.passed

    def test_require_sources(self):
        r = run_l0("数字 42 就是这样", require_sources=True)
        assert not r.passed
        r2 = run_l0("数字 42（出处：orders.jsonl / arXiv:2401）", require_sources=True)
        assert r2.passed

    def test_domain_checklist_merged(self):
        # trade 插件要求 必填段「持仓」「风险」+ 来源
        r = run_l0("正文", domain="trade", require_sources=True)
        assert not r.passed
        r2 = run_l0("持仓：1。风险：来源：orders.jsonl", domain="trade", require_sources=True)
        assert r2.passed

    def test_unknown_domain_degrades(self):
        # 未注册领域：走通用项，降级不阻塞
        r = run_l0("正文", domain="nonexistent")
        assert r.passed
        assert load_domain_checklist("nonexistent") == {}


# ---------- Policy 红线 ----------


class TestPolicy:
    def test_register_and_protect(self):
        reg = PolicyRegistry()
        reg.register("trade", ["orders.jsonl", "workspace/scripts/sim_trade"])
        assert reg.is_protected("trade", "orders.jsonl")
        assert reg.is_protected("trade", "workspace/scripts/sim_trade/deep/file.py")
        assert not reg.is_protected("trade", "workspace/scripts/report")
        assert not reg.is_protected("other", "orders.jsonl")

    def test_unregister_rejected(self):
        # 元规则：红线只增不减
        reg = PolicyRegistry()
        reg.register("trade", ["orders.jsonl"])
        with pytest.raises(PolicyViolation):
            reg.unregister("trade", "orders.jsonl")

    def test_assert_modifiable_raises(self):
        reg = PolicyRegistry()
        reg.register("trade", ["orders.jsonl"])
        with pytest.raises(PolicyViolation):
            reg.assert_modifiable("trade", "orders.jsonl")
        reg.assert_modifiable("trade", "report.html")  # 非红线放行

    def test_plugin_loading(self, tmp_path: Path):
        p = tmp_path / "policy.yaml"
        p.write_text("protected:\n  - config/risk_thresholds\n", encoding="utf-8")
        reg = PolicyRegistry()
        added = reg.load_plugin("trade", p)
        assert added == 1
        assert reg.is_protected("trade", "config/risk_thresholds")


# ---------- 反思链 ----------


def _make_event() -> ReflexionEvent:
    return ReflexionEvent(
        kind="data_missing",
        task="盘前晨报生成",
        summary="新闻列表为空导致晨报跳过新闻段",
        evidence="worklog#42",
        domain="trade",
    )


class TestReflexion:
    def test_parse_json_with_fence(self):
        raw = '```json\n{"cause": "x", "lesson": "y", "trigger": "z", "evidence": "e"}\n```'
        data = parse_reflection(raw)
        assert data is not None and data["cause"] == "x"

    def test_parse_garbage(self):
        assert parse_reflection("没有任何JSON") is None

    def test_validate_rejects_empty(self):
        ok, why = validate_reflection({"cause": "不知道", "lesson": "x", "trigger": "y", "evidence": "e"})
        assert not ok
        ok2, _ = validate_reflection({"cause": "a", "lesson": "b", "trigger": "c", "evidence": "d"})
        assert ok2

    def test_validate_requires_evidence(self):
        ok, why = validate_reflection({"cause": "a", "lesson": "b", "trigger": "c"})
        assert not ok and "evidence" in why

    def test_process_event_writes_lesson(self, tmp_path: Path):
        lesson_path = tmp_path / "lessons.jsonl"
        good = json.dumps(
            {"cause": "新闻源空", "lesson": "空列表要走降级Tier2源", "trigger": "空数据源", "evidence": "w42"}
        )
        ok = process_event(_make_event(), lambda _p: good, lesson_path)
        assert ok
        records = [json.loads(line) for line in lesson_path.read_text().splitlines()]
        assert len(records) == 1 and records[0]["kind"] == "lesson"
        assert records[0]["source_event"] == "data_missing"

    def test_process_event_retries_then_fails(self, tmp_path: Path):
        lesson_path = tmp_path / "lessons.jsonl"
        # 连续两次垃圾输出 → 不入库、返回 False
        ok = process_event(_make_event(), lambda _p: "废话", lesson_path)
        assert not ok
        assert not lesson_path.exists()

    def test_append_lesson_direct(self, tmp_path: Path):
        p = tmp_path / "lessons.jsonl"
        append_lesson(p, {"cause": "c", "lesson": "l", "trigger": "t"}, _make_event())
        assert p.exists()


# ---------- 领域插件 ----------


class TestDomains:
    def test_trade_plugin_five_pieces(self):
        plugin = load_domain("trade")
        assert plugin is not None
        assert plugin.tasks and plugin.checklist and plugin.policy and plugin.metrics
        assert plugin.reviewers and plugin.judge_prompt

    def test_generic_fallback(self):
        fb = generic_fallback()
        assert fb.name == "" and fb.checklist == {}

    def test_load_all(self):
        all_plugins = load_all()
        assert "trade" in all_plugins


# ---------------- reflect_job（P1 采集链） ----------------


# ---------------- reflect_job（P1 采集链） ----------------


def test_reflect_process_event_roundtrip(tmp_path):
    """事件 → generate(prompt) → 结构化质检 → lessons.jsonl（reflexion schema）。"""
    from vxbot.rsi.reflexion import ReflexionEvent, process_event

    seen = []

    def gen(prompt: str) -> str:
        seen.append(prompt)
        return json.dumps(
            {
                "cause": "cron 环境缺代理导致超时",
                "lesson": "cron 脚本必须内置代理回退并设 timeout",
                "trigger": ["超时", "cron", "代理"],
                "evidence": "ConnectTimeout at line 12",
            },
            ensure_ascii=False,
        )

    ev = ReflexionEvent(kind="timeout", task="每日扫描", summary="任务超时", evidence="line 12")
    lessons = tmp_path / "lessons.jsonl"
    assert process_event(ev, gen, lessons) is True
    assert process_event(ev, gen, lessons) is True  # 每事件独立，幂等性由调用方去重
    assert seen and "失败类型: timeout" in seen[0]

    rec = json.loads(lessons.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert rec["kind"] == "lesson" and rec["cause"] and rec["trigger"]
    assert rec["source_event"] == "timeout"


def test_reflect_process_event_rejects_vague(tmp_path):
    """质检丢弃空泛反思（不写文件）。"""
    from vxbot.rsi.reflexion import ReflexionEvent, process_event

    ev = ReflexionEvent(kind="error", task="t", summary="s", evidence="e")
    lessons = tmp_path / "lessons.jsonl"
    vague = json.dumps({"cause": "无", "lesson": "不知道", "trigger": "n/a", "evidence": "x"})
    assert process_event(ev, lambda p: vague, lessons) is False
    assert not lessons.exists()


def test_reflect_job_scan_log_dry_run(tmp_path, capsys):
    from vxbot.rsi import reflect_job

    log = tmp_path / "cron.err.log"
    log.write_text(
        "2026-12-23 start\n"
        "Traceback (most recent call last):\n"
        '  File "/a.py", line 1, in <module>\n'
        "    raise ValueError('boom')\n"
        "ValueError: boom\n",
        encoding="utf-8",
    )
    events = reflect_job.scan_log(log)
    assert events and events[0].kind == "log-error" and "Traceback" in events[0].evidence

    rc = reflect_job.main(["--scan-log", str(log), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "dry-run" in out


def test_reflect_job_missing_key_returns_2(tmp_path, capsys, monkeypatch):
    from vxbot.rsi import reflect_job

    monkeypatch.delenv("VXQUANT_API_KEY", raising=False)
    ev = tmp_path / "e.jsonl"
    ev.write_text('{"kind": "cron-fail", "task": "x", "summary": "s"}\n', encoding="utf-8")
    rc = reflect_job.main(["--events", str(ev)])
    assert rc == 2
    assert "unprocessed" in capsys.readouterr().err


def test_self_critique_capability_constructed():
    """P1 接线：capability 可导入并按 domain 参数构造（pai 挂载后默认生效）。"""
    pytest.importorskip("pydantic_ai")
    from vxbot.capabilities import SelfCritique

    cap = SelfCritique(domain="")
    assert cap.stats == {"checked": 0, "gated": 0, "degraded": 0}
    assert cap.max_retry == 1


# ---------------- L1 独立裁判 + lessons→index 注入（P1） ----------------


class _FakePlugin:
    def __init__(self, judge_prompt: str = "judge rule"):
        self.judge_prompt = judge_prompt


def test_judge_fn_pass_fail_and_error(monkeypatch):
    from vxbot.rsi import judge as judge_mod

    monkeypatch.setenv("VXQUANT_API_KEY", "***")
    calls = []

    def ok_caller(prompt: str, key: str) -> str:
        calls.append(prompt)
        return '{"score": 92, "failures": []}'

    j, reason = judge_mod.make_judge_fn(caller=ok_caller)
    assert reason == ""
    assert j("产出正文", _FakePlugin()) == (True, "")

    def bad_caller(prompt: str, key: str) -> str:
        return '{"score": 55, "failures": ["缺持仓段", "无来源"]}'

    j2, _ = judge_mod.make_judge_fn(caller=bad_caller)
    ok, why = j2("产出正文", _FakePlugin())
    assert ok is False and "缺持仓段" in why

    def broken(prompt: str, key: str) -> str:
        raise RuntimeError("boom")

    j3, _ = judge_mod.make_judge_fn(caller=broken)
    ok3, why3 = j3("产出正文", _FakePlugin())
    assert ok3 is False and "调用失败" in why3  # 绝不静默通过

    # 无 judge_prompt 的域 → L0-only 直接通过
    assert j("x", _FakePlugin(judge_prompt=""))[0] is True

    # 无 key → L1 未接线（None），不阻塞
    monkeypatch.delenv("VXQUANT_API_KEY", raising=False)
    assert judge_mod.make_judge_fn()[0] is None


def test_lessons_injector_roundtrip(tmp_path):
    import json as _json
    from datetime import datetime

    from vxbot.agent.pai import INDEX_MARKER, make_index_injector

    lessons = tmp_path / "rsi-lessons.jsonl"
    lessons.write_text(
        _json.dumps(
            {
                "ts": datetime(2026, 12, 23, 9, 0).timestamp(),
                "kind": "lesson",
                "cause": "代理超时",
                "lesson": "cron 脚本内置代理回退",
                "trigger": "超时,代理",
                "evidence": "e",
                "source_event": "timeout",
                "domain": "",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    inj = make_index_injector(None, lessons_path=lessons)  # bundle=None：只注入教训
    out = inj([])
    assert len(out) == 1
    content = str(out[0].parts[0].content)
    assert INDEX_MARKER in content and "RSI 近期教训" in content
    assert "cron 脚本内置代理回退" in content and "[2026-12-23][timeout]" in content

    # 内容不变 → 不重建（prompt cache 语义：同 content 时返回原对象）
    out2 = inj(out)
    assert out2 is out

    # 追加新教训 → content 变化 → 重建
    with lessons.open("a", encoding="utf-8") as fh:
        fh.write(
            _json.dumps(
                {
                    "ts": 1.0,
                    "kind": "lesson",
                    "cause": "c2",
                    "lesson": "新教训",
                    "trigger": "t",
                    "evidence": "e",
                    "source_event": "k2",
                    "domain": "",
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    out3 = inj(out)
    assert out3 is not out and "新教训" in str(out3[0].parts[0].content)


def test_mounted_with_judge_and_lessons():
    """挂载面验证：build_agent 所用的构造参数存在（不实际跑 agent）。"""
    import os as _os

    from vxbot.agent.pai import make_index_injector
    from vxbot.rsi.judge import make_judge_fn
    from vxbot.rsi.reflexion import default_lessons_path

    _os.environ.pop("VXQUANT_API_KEY", None)
    j, _ = make_judge_fn()
    assert j is None  # 无 key → 只跑 L0，不阻塞
    inj = make_index_injector(None, lessons_path=default_lessons_path())
    assert callable(inj)
