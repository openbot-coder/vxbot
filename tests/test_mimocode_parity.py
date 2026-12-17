"""mimocode-parity：provider-overflow 三级降级链 + 逐轮落盘。"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel

from vxbot.agent import compaction, core


def req(*parts):
    return ModelRequest(parts=list(parts))


def resp(*parts):
    return ModelResponse(parts=list(parts))


def make_cfg(tmp_path):
    return SimpleNamespace(
        state_dir=str(tmp_path),
        max_steps=5,
        context_window=128000,
        compaction_target_fraction=0.35,
        model=None,
    )


def _overflow_history():
    media = BinaryContent(data=b"\x89PNG" + b"\x00" * 3000, media_type="image/png")
    msgs = [req(UserPromptPart(content=["看图", media]))]
    for i in range(5):
        msgs.append(resp(ToolReturnPart(tool_name="read_file", content="y" * 9000, tool_call_id=f"c{i}")))
        msgs.append(resp(TextPart(content=f"第{i}步")))
    return msgs


def test_degrade_history_stage1_strips_media_and_clamps():
    out = compaction.degrade_history(_overflow_history(), 1)
    assert len(out) == len(_overflow_history())
    assert not any(
        isinstance(i, BinaryContent)
        for m in out
        for p in getattr(m, "parts", [])
        for i in (p.content if isinstance(p.content, list) else [])
    )
    assert all(
        len(str(p.content)) <= 4030 for m in out for p in getattr(m, "parts", []) if isinstance(p, ToolReturnPart)
    )


def test_degrade_history_stage2_truncates():
    out = compaction.degrade_history(_overflow_history(), 2)
    assert len(out) <= len(_overflow_history())


def test_run_agent_degrades_on_prompt_overflow(tmp_path):
    """provider 400「Prompt exceeds max length」→ 降级收缩后重试成功，而非任务失败。"""
    calls = {"n": 0}

    def fn(messages, info):
        calls["n"] += 1
        if calls["n"] == 1:
            return ModelResponse(parts=[TextPart(content="第一轮完成")])
        if calls["n"] == 2:
            # 任务二：空回复触发 nudge 重跑（保证第二轮落盘 saved_len>0）
            return ModelResponse(parts=[])
        if calls["n"] == 3:
            raise ModelHTTPError(
                400, "fast", {"message": "Prompt exceeds max length", "type": "upstream_error", "code": "1261"}
            )
        return ModelResponse(parts=[TextPart(content="降级后完成")])

    model = FunctionModel(function=fn)
    out1 = asyncio.run(core.run_agent("任务一", make_cfg(tmp_path), model=model))
    out2 = asyncio.run(core.run_agent("任务二", make_cfg(tmp_path), model=model))
    assert out1.startswith("第一轮完成")
    assert out2.startswith("降级后完成")


def test_run_agent_non_overflow_http_error_fails_fast(tmp_path):
    """非超限的 HTTP 错误（如 502）不进降级链，直接按原口径失败。"""
    calls = {"n": 0}

    def fn(messages, info):
        calls["n"] += 1
        raise ModelHTTPError(502, "fast", {"message": "bad gateway"})

    model = FunctionModel(function=fn)
    out = asyncio.run(core.run_agent("任务", make_cfg(tmp_path), model=model))
    assert "LLM 调用失败" in out
    assert calls["n"] == 1


def test_run_agent_saves_each_round(tmp_path):
    """逐轮落盘：每一轮 run 成功后 conversations 记录即更新（kill 不丢当轮）。"""
    import json as _json
    import sqlite3 as _sqlite3

    rounds = {"n": 0}

    def fn(messages, info):
        rounds["n"] += 1
        return ModelResponse(parts=[TextPart(content=f"第{rounds['n']}轮完成")])

    model = FunctionModel(function=fn)
    out = asyncio.run(core.run_agent("逐轮任务", make_cfg(tmp_path), model=model))
    assert out.startswith("第1轮完成")
    db = _sqlite3.connect(tmp_path / "sessions.db")
    rows = db.execute("SELECT entry_json, entry_text FROM entries").fetchall()
    db.close()
    assert rows
    blob = _json.dumps(rows, ensure_ascii=False)
    assert "第1轮完成" in blob
