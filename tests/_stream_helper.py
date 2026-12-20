"""测试辅助：让 FunctionModel 支持流式请求，且保留脚本里的精确 usage。

run_agent 用 event_stream_handler 从 run() 的事件流提取 token 增量。
pydantic-ai 在提供 handler 时内部走 request_stream，故 FunctionModel 需要
stream_function；且此时 usage 来自 stream 估算而非脚本。本模块提供一个
FunctionModel 子类：复用同一份 function 脚本，把 ModelResponse 转成流式增量，
并让 streamed response 的 usage 固定返回脚本里的精确值，保持测试语义不变。
真实模型由 API 返回 usage，不受此辅助影响。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

from pydantic_ai._instrumentation import get_instructions
from pydantic_ai.models.function import (
    AgentInfo,
    DeltaToolCall,
    FunctionModel,
    FunctionStreamedResponse,
)
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.usage import RequestUsage


class _ExactUsageStream(FunctionStreamedResponse):
    """FunctionStreamedResponse：usage 固定返回脚本精确值，忽略流过程中的估算累加。"""

    def __init__(self, *args, exact_usage: RequestUsage, finish_reason=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._exact_usage = exact_usage
        if finish_reason is not None:
            self.finish_reason = finish_reason

    @property
    def usage(self) -> RequestUsage:
        return self._exact_usage


async def _iter_deltas(response: ModelResponse):
    """把 ModelResponse 的 parts 转成流式增量（逐字符，贴近真实 token 流）。"""
    emitted = False
    for part in response.parts:
        if isinstance(part, TextPart) and part.content:
            for ch in part.content:
                emitted = True
                yield ch
        elif isinstance(part, ToolCallPart):
            emitted = True
            yield {1: DeltaToolCall(name=part.tool_name, json_args=part.args_as_json_str())}
    if not emitted:
        yield ""


class ScriptedStreamModel(FunctionModel):
    """FunctionModel 子类：request_stream 走脚本回放，usage 用脚本精确值。"""

    @asynccontextmanager
    async def request_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        response = self.function(messages, self._agent_info(model_request_parameters, messages, model_settings))
        if asyncio.iscoroutine(response):
            response = await response
        if not isinstance(response, ModelResponse):
            # 异常脚本（boom/flaky/cancelled）在 stream 路径同样要抛出来
            raise response
        response.model_name = self._model_name
        yield _ExactUsageStream(
            model_request_parameters=model_request_parameters,
            _model_name=self._model_name,
            _iter=_iter_deltas(response),
            exact_usage=response.usage,
            finish_reason=response.finish_reason,
        )

    def _agent_info(self, model_request_parameters, messages, model_settings):
        return AgentInfo(
            function_tools=model_request_parameters.declared_function_tools,
            allow_text_output=model_request_parameters.allow_text_output,
            output_tools=model_request_parameters.output_tools,
            model_settings=model_settings,
            model_request_parameters=model_request_parameters,
            instructions=get_instructions(messages),
        )


def streamable_model(function, **kwargs: Any):
    """构造一个同时支持 run() 与 event_stream_handler 的 FunctionModel。"""
    return ScriptedStreamModel(function=function, **kwargs)
