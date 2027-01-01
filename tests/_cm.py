"""CodeMode（唯一工具体系）下测试驱动工具的公共辅助。

issue #67 起 `native` 工具模式已删除：模型可见面只有 run_code / subagent /
compact / use_skill 四个工具，其余 20 个工具折进 run_code 沙箱。
测试脚本里要「调某个工具」时用 `tool_script_message()` 生成对应的一轮响应。
"""

from __future__ import annotations

from pydantic_ai.messages import ModelResponse, ToolCallPart

NATIVE_TOOLS = frozenset({"subagent", "compact", "use_skill"})  # 仍是原生可见工具，不进沙箱


def tool_script_message(tool_name: str, args: dict | None = None, tool_call_id: str = "c1") -> ModelResponse:
    """构造一次工具调用响应：沙箱函数包成 run_code，原生工具直接调用。"""
    payload = dict(args or {})
    if tool_name in NATIVE_TOOLS:
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=payload, tool_call_id=tool_call_id)])
    code = f"await {tool_name}(**{payload!r})" if payload else f"await {tool_name}()"
    return ModelResponse(parts=[ToolCallPart(tool_name="run_code", args={"code": code}, tool_call_id=tool_call_id)])
