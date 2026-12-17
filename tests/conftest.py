# FunctionModel(function=...) 自动派生 stream_function：core.run_agent 已切流式（issue #16），
# 老测试只给 function 也能走 run_stream（整段一次 yield，语义与原非流式一致）。
import inspect as _inspect
import json as _json
from contextlib import asynccontextmanager as _acm

from pydantic_ai.messages import ModelResponse as _MR
from pydantic_ai.messages import TextPart as _TP
from pydantic_ai.messages import ToolCallPart as _TCP
from pydantic_ai.models.function import DeltaToolCall as _DTC
from pydantic_ai.models.function import FunctionModel as _FM

_orig_fm_init = _FM.__init__


def _fm_init(self, function=None, stream_function=None, **kwargs):
    if stream_function is None and function is not None:
        _holder = {}
        self._usage_holder = _holder

        async def _sf(messages, info):
            r = function(messages, info)
            if _inspect.isawaitable(r):
                r = await r
            _holder["resp"] = r
            yielded = False
            if isinstance(r, _MR):
                for _p in r.parts:
                    if isinstance(_p, _TP):
                        yield _p.content
                        yielded = True
                    elif isinstance(_p, _TCP):
                        yield {
                            0: _DTC(
                                name=_p.tool_name,
                                json_args=_json.dumps(_p.args_as_dict()) if _p.args is not None else None,
                                tool_call_id=_p.tool_call_id,
                            )
                        }
                        yielded = True
            if not yielded:
                # 空回复（无 parts）：至少吐一个空串让流合法，空语义由上层判定
                yield ""
            return

        stream_function = _sf
    _orig_fm_init(self, function=function, stream_function=stream_function, **kwargs)


_FM.__init__ = _fm_init


def _patch_streamed_usage():
    """流式下 FunctionModel 的 usage 只按字符估算，测试注入的 RequestUsage 会被丢掉；
    在 request_stream 层把 function 响应里的 usage 原样还给 StreamedResponse（issue #16）。"""
    from pydantic_ai.models.function import FunctionStreamedResponse as _FSR

    _sr_usage = _FSR.usage

    def _usage_getter(self):
        fixed = getattr(self, "_fixed_usage", None)
        if fixed is not None:
            return fixed
        return _sr_usage.fget(self)

    _FSR.usage = property(_usage_getter)

    @_acm
    async def _req_stream(self, messages, model_settings, model_request_parameters, run_context=None):
        async with _orig_req_stream(self, messages, model_settings, model_request_parameters, run_context) as resp:
            full = getattr(self, "_usage_holder", {}).get("resp")
            if full is not None and getattr(full, "usage", None) is not None and full.usage.has_values():
                resp._fixed_usage = full.usage
            if full is not None and getattr(full, "finish_reason", None):
                resp.finish_reason = full.finish_reason
            yield resp

    _FM.request_stream = _req_stream


_orig_req_stream = _FM.request_stream
_patch_streamed_usage()
