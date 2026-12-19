"""The `ReplyGuard`: nudge the model when it replies with nothing or hits the length cap.

Extracted from the retired `VxHarness.after_model_request`: an empty reply is
retried with an instructive nudge up to `empty_limit` times, then terminates with
`EmptyReplyExceeded`; a reply cut off by `finish_reason='length'` is retried with a
"continue from where you stopped" nudge. This mirrors harness's guard-style
capabilities (`DetectLoops`, `DenyUnanswered`) that interrupt unproductive replies.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import AgentRunError, ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart, ToolCallPart

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext
    from pydantic_ai.tools import RunContext

    from ...agent.pai import AgentDeps

logger = logging.getLogger(__name__)

EMPTY_LIMIT = 3
"""Consecutive empty replies allowed before the run is stopped."""

EMPTY_NUDGE = (
    "上一轮你既没有输出任何文字，也没有调用工具。不要留空："
    "如果需要继续，请调用 bash；如果任务已完成，请直接给出简短的最终答复。"
)
"""Retry feedback sent on an empty reply."""

TRUNCATION_NUDGE = "[harness] 上一条输出达到长度上限被截断，请从中断处继续，不要重复已输出的内容。"
"""Retry feedback sent when the response hit the output length cap."""


class EmptyReplyExceeded(AgentRunError):
    """Raised when the model emits `empty_limit` consecutive empty replies.

    Subclasses `AgentRunError` (as harness's `LoopDetectedError` does) so callers
    that already stop on agent run errors stop on this one too. `core.run_agent`
    turns it into a diagnostic message.
    """


@dataclass(kw_only=True)
class ReplyGuard(AbstractCapability[Any]):
    """Interrupt empty or truncated replies with nudges, and record thinking text.

    State (`empty_replies`, `last_thinking`) lives on `AgentDeps`, so the guard is
    stateless across runs and needs no `for_run` isolation.
    """

    id: str | None = "vxbot_reply_guard"
    empty_limit: int = EMPTY_LIMIT
    empty_nudge: str = EMPTY_NUDGE
    truncation_nudge: str = TRUNCATION_NUDGE

    @staticmethod
    def _notify(callback: Any, **event: Any) -> None:
        """Progress callback errors never break the agent loop."""
        if callback is None:
            return
        try:
            callback(event)
        except Exception as exc:  # pragma: no cover - isolated by design
            logger.warning("进度回调异常：%s: %s", type(exc).__name__, exc)

    async def after_model_request(
        self, ctx: RunContext[AgentDeps], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        deps = ctx.deps
        calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        text = "".join(p.content for p in response.parts if isinstance(p, TextPart)).strip()
        thinking = "".join(p.content for p in response.parts if isinstance(p, ThinkingPart)).strip()
        if thinking:
            deps.last_thinking = thinking
        if not calls and not text:
            deps.empty_replies += 1
            logger.warning(
                "[harness] 模型空回复 %d/%d（finish_reason=%s）",
                deps.empty_replies,
                self.empty_limit,
                response.finish_reason,
            )
            if deps.empty_replies >= self.empty_limit:
                raise EmptyReplyExceeded(f"模型连续 {self.empty_limit} 轮空回复")
            self._notify(
                deps.on_progress,
                phase="empty_retry",
                turn=deps.step,
                input_tokens=deps.input_tokens,
                cached_tokens=deps.cached_tokens,
                output_tokens=deps.output_tokens,
                description=f"模型空回复 {deps.empty_replies}/{self.empty_limit}，已提示重试",
            )
            raise ModelRetry(self.empty_nudge)
        if not calls and response.finish_reason == "length":
            logger.debug("[harness] 输出被截断（finish_reason=length），提示模型继续")
            self._notify(
                deps.on_progress,
                phase="truncated_retry",
                turn=deps.step,
                description="输出被截断，已提示继续",
            )
            raise ModelRetry(self.truncation_nudge)
        deps.empty_replies = 0
        return response
