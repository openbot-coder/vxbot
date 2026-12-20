"""The `SteerCapability`: drain queued steer messages into the next model request.

Extracted from the retired `VxHarness.before_model_request`: a run can append user
messages mid-flight (steer), and this capability feeds them into the next request
before the model is called. It also increments the per-run step counter, which the
progress reporter and tools read.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic_ai.capabilities import AbstractCapability

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext
    from pydantic_ai.tools import RunContext

    from ...agent.pai import AgentDeps


@dataclass(kw_only=True)
class SteerCapability(AbstractCapability[Any]):
    """Inject steer messages and count model-request steps.

    Every `before_model_request`, this drains `deps.steer` and enqueues each item as
    a user part via `steer_user_content`, preserving the v0.4 steer semantics. It
    also bumps `deps.step`, the turn number reported to progress callbacks.

    `steer_user_content` is imported lazily from `agent.core` to avoid the import
    cycle (`core` builds the agent; this capability is attached to it).
    """

    id: str | None = "vxbot_steer"

    async def before_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        deps = ctx.deps
        deps.step += 1
        for extra in deps.steer.drain() if deps.steer is not None else []:
            from ...agent.core import steer_user_content  # lazy: avoid core <-> capabilities cycle

            ctx.enqueue(steer_user_content(extra))
        return request_context
