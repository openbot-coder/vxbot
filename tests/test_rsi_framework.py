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
        records = [json.loads(l) for l in lesson_path.read_text().splitlines()]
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
