"""issue #35：RSI DEFAULT_LESSONS 硬编码生产机路径，跨环境静默失效。

reflexion.py 原模块级常量 ``DEFAULT_LESSONS`` 在 import 时锁死
``/home/qbot/workspace/memory/rsi-lessons.jsonl``：其它环境 pai 注入永远为空、
reflect_job 会去创建 /home/qbot 目录，RSI 链路「看起来开着、实际没接」。
改为运行时解析的 ``default_lessons_path()``：RSI_LESSONS_PATH 环境变量优先，
否则挂用户目录 ~/.vxbot/memory/，与 pai.make_index_injector 共用同一解析。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vxbot.rsi.reflexion import ReflexionEvent, append_lesson, default_lessons_path


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch):
    """每个用例先清掉 RSI_LESSONS_PATH，避免外部环境串味。"""
    monkeypatch.delenv("RSI_LESSONS_PATH", raising=False)


def test_default_path_no_production_hardcode():
    """默认路径不含 /home/qbot，解析到用户目录下的 .vxbot/memory。"""
    p = default_lessons_path()
    assert "/home/qbot" not in str(p)
    assert p == Path.home() / ".vxbot" / "memory" / "rsi-lessons.jsonl"


def test_env_override_takes_priority(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """RSI_LESSONS_PATH 环境变量覆盖默认值。"""
    target = tmp_path / "custom" / "lessons.jsonl"
    monkeypatch.setenv("RSI_LESSONS_PATH", str(target))
    assert default_lessons_path() == target


def test_pai_injector_shares_same_resolution(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """pai.make_index_injector 与 reflexion 共用同一解析结果（env 覆盖一致生效）。"""
    from vxbot.agent.pai import make_index_injector

    monkeypatch.setenv("RSI_LESSONS_PATH", str(tmp_path / "lessons.jsonl"))
    p = default_lessons_path()
    assert p == Path(tmp_path / "lessons.jsonl")
    inj = make_index_injector(None, lessons_path=p)
    assert callable(inj)
    # lessons 文件不存在时读取容错：注入不炸、messages 原样返回
    messages: list[object] = []
    assert inj(messages) is messages


def test_fresh_dir_write_and_read(tmp_path: Path):
    """全新临时目录：不预建父目录直接写，能正确创建并读回（不再 FileNotFoundError）。"""
    target = tmp_path / "brand-new" / "nested" / "lessons.jsonl"
    event = ReflexionEvent(kind="error", task="写 lessons", summary="冒烟", evidence="e-35")
    lesson = {"cause": "父目录不存在", "lesson": "写入前先 mkdir", "trigger": ("mkdir", "lessons")}
    append_lesson(target, lesson, event)  # append_lesson 负责创建父目录
    assert target.exists()
    record = json.loads(target.read_text(encoding="utf-8").splitlines()[0])
    assert record["cause"] == "父目录不存在"
    assert record["source_event"] == "error"
    # 追加第二条不覆盖（append-only）
    append_lesson(target, {**lesson, "cause": "第二条"}, event)
    assert len(target.read_text(encoding="utf-8").splitlines()) == 2


def test_reflect_job_default_lessons_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    """reflect_job CLI 未显式传 --lessons 时走 default_lessons_path 解析（env 覆盖生效）。"""
    from vxbot.rsi.reflect_job import main

    monkeypatch.setenv("RSI_LESSONS_PATH", str(tmp_path / "cli" / "lessons.jsonl"))
    events_file = tmp_path / "events.jsonl"
    events_file.write_text(
        json.dumps({"kind": "timeout", "task": "跑批", "summary": "超时", "evidence": "e", "domain": ""}) + "\n",
        encoding="utf-8",
    )
    # dry-run：只解析路径并列事件，不调 LLM 不写文件
    rc = main(["--dry-run", "--events", str(events_file)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "events=1" in out
