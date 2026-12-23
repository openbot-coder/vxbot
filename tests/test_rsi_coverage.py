"""RSI 模块覆盖率补齐：裁判解析边界、策略/反思防御分支、自评门 L1/L2 与采集 CLI。"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

import pytest
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from vxbot.capabilities.self_critique._capability import DEGRADE_PREFIX, SelfCritique
from vxbot.rsi import judge as judge_mod
from vxbot.rsi import reflect_job, reflexion
from vxbot.rsi.domains import load_domain
from vxbot.rsi.policy import PolicyRegistry


def _resp(text: str) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content=text)])


async def _gate(cap: SelfCritique, text: str) -> ModelResponse:
    return await cap.after_model_request(None, request_context=None, response=_resp(text))


class TestJudgeParser:
    @pytest.mark.parametrize(
        "raw",
        ['```json\n{"score": 90}\n```', '```\n{"score": 90}\n```', 'prefix {"score": 90} suffix'],
    )
    def test_parse_fenced_and_inline_json(self, raw: str):
        assert judge_mod._parse_score_payload(raw) == {"score": 90}

    @pytest.mark.parametrize("raw", ["no json", "{", "{bad}", "[1, 2]"])
    def test_parse_invalid_returns_none(self, raw: str):
        assert judge_mod._parse_score_payload(raw) is None

    def test_missing_score_rejected(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("VXQUANT_API_KEY", "k")
        fn, _ = judge_mod.make_judge_fn(caller=lambda _p, _k: '{"failures": ["空泛"]}')
        ok, why = fn("产出", types.SimpleNamespace(judge_prompt="打分"))
        assert not ok and "缺少数值 score" in why

    def test_unparseable_rejected(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("VXQUANT_API_KEY", "k")
        fn, _ = judge_mod.make_judge_fn(caller=lambda _p, _k: "无法解析")
        ok, why = fn("产出", types.SimpleNamespace(judge_prompt="打分"))
        assert not ok and "无法解析" in why


class TestPolicyAndReflexionEdges:
    def test_register_empty_domain_rejected(self):
        with pytest.raises(ValueError, match="domain 不能为空"):
            PolicyRegistry().register("", ["x"])

    def test_load_plugin_missing_file(self, tmp_path: Path):
        assert PolicyRegistry().load_plugin("trade", tmp_path / "missing.yaml") == 0

    def test_snapshot_sorted(self):
        reg = PolicyRegistry()
        reg.register("trade", ["b", "a"])
        assert reg.snapshot() == {"trade": ["a", "b"]}

    def test_validate_missing_required_field(self):
        ok, why = reflexion.validate_reflection({"cause": "x", "lesson": "y"})
        assert not ok and "缺少字段" in why

    def test_validate_non_object(self):
        ok, why = reflexion.validate_reflection("not a dict")
        assert not ok and "不是 JSON 对象" in why

    def test_parse_reflection_bad_json(self):
        assert reflexion.parse_reflection("{broken") is None
        assert reflexion.parse_reflection("prefix {bad} suffix") is None

    def test_load_domain_missing(self):
        assert load_domain("__nonexistent_domain_for_test__") is None


class TestSelfCritiqueLayers:
    def test_l1_rejection_and_retry_then_degrade(self):
        cap = SelfCritique(domain="", judge_fn=lambda _text, _plugin: (False, "证据不足"))
        with pytest.raises(ModelRetry, match="L1裁判打回: 证据不足"):
            asyncio.run(_gate(cap, "初稿"))
        assert cap.stats["gated"] == 1

        out = asyncio.run(_gate(cap, "初稿"))
        assert DEGRADE_PREFIX in out.parts[0].content
        assert cap.stats["degraded"] == 1

    def test_l2_refine_replaces_text(self):
        cap = SelfCritique(
            domain="",
            require_sources=True,
            refine_fn=lambda _text, _why: "修订稿 来源：官方",
        )
        out = asyncio.run(_gate(cap, "初稿无标注"))
        assert out.parts[0].content == "修订稿 来源：官方"
        assert cap.stats["gated"] == 1 and cap.stats["degraded"] == 0

    def test_replace_text_appends_when_no_text_part(self):
        resp = ModelResponse(parts=[ToolCallPart(tool_name="t", args="{}", tool_call_id="1")])
        out = SelfCritique._replace_text(resp, "补充文本")
        assert any(isinstance(p, TextPart) and p.content == "补充文本" for p in out.parts)


class TestReflectJob:
    def test_make_generate_no_key(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.delenv("VXQUANT_API_KEY", raising=False)
        assert reflect_job.make_generate() == (None, "VXQUANT_API_KEY 未设置")

    def test_make_generate_with_key(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("VXQUANT_API_KEY", "k")
        fake_resp = types.SimpleNamespace(
            raise_for_status=lambda: None,
            json=lambda: {"choices": [{"message": {"content": "归因结果"}}]},
        )
        fake_requests = types.SimpleNamespace(post=lambda *a, **kw: fake_resp)
        monkeypatch.setitem(sys.modules, "requests", fake_requests)
        gen, reason = reflect_job.make_generate()
        assert reason == "" and gen("prompt") == "归因结果"

    def test_load_events_skips_bad_lines(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        p = tmp_path / "events.jsonl"
        p.write_text('{"kind":"cron","task":"t","summary":"s"}\n\n{bad}\n', encoding="utf-8")
        events = reflect_job.load_events_jsonl(p)
        assert len(events) == 1 and events[0].kind == "cron"
        assert "[skip]" in capsys.readouterr().err

    def test_scan_log_traceback_and_error_lines(self, tmp_path: Path):
        p = tmp_path / "a.err.log"
        p.write_text(
            "INFO start\n"
            "Traceback (most recent call last):\n"
            '  File "x.py", line 1\n'
            "    raise RuntimeError\n"
            "RuntimeError: boom\n"
            "plain line ends block\n"
            "ERROR something failed\n",
            encoding="utf-8",
        )
        events = reflect_job.scan_log(p)
        assert len(events) == 1
        assert events[0].kind == "log-error" and "Traceback" in events[0].summary

    def test_scan_log_trailing_traceback_flushed(self, tmp_path: Path):
        p = tmp_path / "tail.err.log"
        p.write_text(
            'Traceback (most recent call last):\n  File "x.py", line 1\n',
            encoding="utf-8",
        )
        events = reflect_job.scan_log(p)
        assert len(events) == 1 and "Traceback" in events[0].summary

    def test_scan_log_two_consecutive_tracebacks(self, tmp_path: Path):
        p = tmp_path / "two.err.log"
        p.write_text(
            "Traceback (most recent call last):\n"
            '  File "a.py", line 1\n'
            "Traceback (most recent call last):\n"
            '  File "b.py", line 2\n',
            encoding="utf-8",
        )
        assert len(reflect_job.scan_log(p)) == 2

    def test_scan_log_only_errors(self, tmp_path: Path):
        p = tmp_path / "b.err.log"
        p.write_text("ERROR one\nERROR two\n", encoding="utf-8")
        events = reflect_job.scan_log(p)
        assert len(events) == 1 and "ERROR one" in events[0].summary

    def test_main_no_events(self, capsys: pytest.CaptureFixture[str]):
        assert reflect_job.main([]) == 0
        assert "no events" in capsys.readouterr().out

    def test_main_dry_run(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]):
        p = tmp_path / "events.jsonl"
        p.write_text('{"kind":"cron","task":"t","summary":"s"}\n', encoding="utf-8")
        assert reflect_job.main(["--events", str(p), "--dry-run"]) == 0
        assert "dry-run" in capsys.readouterr().out

    def test_main_no_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
        monkeypatch.delenv("VXQUANT_API_KEY", raising=False)
        p = tmp_path / "events.jsonl"
        p.write_text('{"kind":"cron","task":"t","summary":"s"}\n', encoding="utf-8")
        assert reflect_job.main(["--events", str(p)]) == 2
        assert "unprocessed" in capsys.readouterr().err

    def test_main_processes_with_stdin_and_scan_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        log = tmp_path / "x.log"
        log.write_text("ERROR boom\n", encoding="utf-8")
        monkeypatch.setattr(reflect_job, "make_generate", lambda: (lambda _p: "{}", ""))
        calls: list[int] = []
        monkeypatch.setattr(
            reflect_job,
            "process_event",
            lambda _ev, _gen, _path: (calls.append(1), True)[1],
        )
        monkeypatch.setattr(
            reflect_job,
            "load_events_jsonl",
            lambda _p: [reflexion.ReflexionEvent(kind="cron", task="t", summary="s", evidence="", domain="")],
        )
        lessons = tmp_path / "lessons.jsonl"
        assert reflect_job.main(["--stdin", "--scan-log", str(log), "--lessons", str(lessons)]) == 0
        assert len(calls) == 2 and "lessons_appended=2" in capsys.readouterr().out
