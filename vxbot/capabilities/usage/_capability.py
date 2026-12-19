"""The `UsageAccounting`: accumulate token usage from each model response.

Extracted from the retired `VxHarness.after_model_request` billing half. Token
counts are written onto `AgentDeps` fields so the progress footer and tools can
read a running total. This is accounting only — it does not enforce limits
(`UsageLimits` still does that in `core.run_agent`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.messages import ModelResponse

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext
    from pydantic_ai.tools import RunContext

    from ...agent.pai import AgentDeps


@dataclass(kw_only=True)
class UsageAccounting(AbstractCapability[Any]):
    """Accumulate input / cache-read / output tokens into `deps` after each response.

    The counters (`input_tokens`, `cached_tokens`, `output_tokens`) live on
    `AgentDeps` and feed the progress footer. Keeping this as its own capability
    mirrors harness's `SpendLimits` separation of accounting from gating.
    """

    id: str | None = "vxbot_usage"

    async def after_model_request(
        self, ctx: RunContext[AgentDeps], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        deps = ctx.deps
        usage = response.usage
        deps.input_tokens += int(usage.input_tokens or 0)
        deps.cached_tokens += int(usage.cache_read_tokens or 0)
        deps.output_tokens += int(usage.output_tokens or 0)
        return response
