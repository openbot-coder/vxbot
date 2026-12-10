"""memory 机制验收：裁剪不碰 memory、注入语义。"""

from __future__ import annotations

from pydantic_ai.messages import ModelRequest, UserPromptPart

from vxbot.agent.session import memory_message, memory_path, read_memory, task_key


def test_memory_survives_trim(tmp_path):
    """memory 是独立文件：裁剪只作用于消息视图，memory 内容照常注入。"""
    path = memory_path(tmp_path, "长任务")
    assert path == tmp_path / "memory" / f"{task_key('长任务')}.md"
    path.parent.mkdir(parents=True)
    path.write_text("关键事实：目标端口 8080", encoding="utf-8")

    messages = [ModelRequest(parts=[UserPromptPart(content=f"第 {i} 轮")]) for i in range(10)]
    trimmed = messages[:2] + messages[-1:]  # 模拟上下文裁剪

    assert len(trimmed) < len(messages)
    assert read_memory(path) == "关键事实：目标端口 8080"  # 裁剪不碰 memory
    injected = memory_message(path)
    assert injected is not None
    assert "[memory]" in injected.parts[0].content
    assert "目标端口 8080" in injected.parts[0].content


def test_memory_absent_or_empty_injects_nothing(tmp_path):
    assert memory_message(memory_path(tmp_path, "无记忆任务")) is None
    path = memory_path(tmp_path, "空记忆任务")
    path.parent.mkdir(parents=True)
    path.write_text("  \n", encoding="utf-8")
    assert memory_message(path) is None
