"""The `ProgressReporter`: emit a `waiting_model` progress event before each request.

Extracted from the retired `VxHarness.before_model_request` progress half. The
context-occupancy fraction prefers the provider-reported `context_window_used`
and falls back to an official public token estimate. Ordering is constrained to
run after `SteerCapability` (so `deps.step` is current) — harness uses the same
`get_ordering` mechanism to place capabilities deterministically.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic_ai.capabilities import AbstractCapability, CapabilityOrdering

from ..steer import SteerCapability

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext
    from pydantic_ai.tools import RunContext

    from ...agent.pai import AgentDeps

logger = logging.getLogger(__name__)


def context_fraction(ctx: Any, deps: Any) -> float | None:
    """Context occupancy: provider-reported value first, public estimate fallback."""
    used = ctx.context_window_used
    if used is not None:
        return round(float(used), 4)
    window = int(getattr(deps.cfg, "context_window", 0) or 0)
    if window <= 0:
        return None
    from pydantic_ai_harness.compaction import estimate_token_count

    tokens = estimate_token_count(list(ctx.messages))
    return round(min(1.0, tokens / window), 4)


@dataclass(kw_only=True)
class ProgressReporter(AbstractCapability[Any]):
    """Report `waiting_model` progress with turn, token counters and context fraction.

    Reads state written by `SteerCapability` (step) and `UsageAccounting` (token
    counters). Other phases (`compacting`, tool progress) are emitted by the tools
    themselves via `notify_progress`.
    """

    id: str | None = "vxbot_progress"

    def get_ordering(self) -> CapabilityOrdering:
        """Run after steer injection so the reported turn number is current."""
        return CapabilityOrdering(wrapped_by=[SteerCapability])

    @staticmethod
    def _notify(callback: Any, **event: Any) -> None:
        if callback is None:
            return
        try:
            callback(event)
        except Exception as exc:  # pragma: no cover - isolated by design
            logger.warning("进度回调异常：%s: %s", type(exc).__name__, exc)

    async def before_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        deps = ctx.deps
        self._notify(
            deps.on_progress,
            phase="waiting_model",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            thinking=deps.last_thinking,
            context_fraction=context_fraction(ctx, deps),
            **deps.last_tool,
        )
        return request_context
