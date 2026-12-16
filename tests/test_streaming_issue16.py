"""issue #16：run_agent 流式调用（aisix 流式只按 30s 空闲计时）+ streaming 进度事件。"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent import core


def make_cfg(tmp_path):
    return SimpleNamespace(
        state_dir=str(tmp_path),
        max_steps=5,
        context_window=128000,
        compaction_target_fraction=0.35,
        model=None,
    )


def test_run_agent_streams_progress_and_returns_result(tmp_path):
    """run_stream 路径：最终输出正确，且广播 phase=streaming 增量事件。"""
    model = FunctionModel(function=lambda messages, info: ModelResponse(parts=[TextPart(content="任务完成")]))
    progress = []

    def on_progress(event):
        progress.append(event)

    out = asyncio.run(
        core.run_agent("流式冒烟", make_cfg(tmp_path), on_progress=on_progress, model=model)
    )
    assert out.startswith("任务完成")
    phases = [e.get("phase") for e in progress]
    assert "streaming" in phases
    streaming = [e for e in progress if e.get("phase") == "streaming"]
    assert streaming and all("partial" in e for e in streaming)


def test_format_progress_streaming_phase(tmp_path):
    """bridge 渲染：streaming 阶段显示已生成内容。"""
    from vxbot.im.wecom.bridge import format_progress

    text = format_progress(
        {"phase": "streaming", "partial": "正在计算的中间结果…"},
        started=0.0,
    )
    assert "流式生成回复中" in text
    assert "正在计算的中间结果" in text
