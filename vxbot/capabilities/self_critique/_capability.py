"""RSI 自评门 capability（P0②）：产出必过门的运行时执行器（元纪律 1）。

分层执行（配套 ``vxbot.rsi.checklist``）：
- **L0 代码判**：程序化硬检查（超时/必填段/来源），零 token、恒定生效
- **L1 独立裁判**：注入的 ``judge_fn``（物理独立会话），失败即打回
- **L2 精修**：注入的 ``refine_fn``（按判改稿后重判）；未注入跳过

处置策略（照 ReplyGuard 的 ModelRetry+计数器模式）：
- 首次未通过 → ``ModelRetry`` 把具体失败项发回模型重做
- 二次仍未过 → **降级标注放行**（文首插入警告，数据不改动、不编造）
- 全部通过 → 复位计数，原样放行；``stats`` 累计进程级计数

默认 **不挂载**（零侵入）；挂载方式见 docs/rsi-implementation-plan.md。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Callable

from pydantic_ai.capabilities import AbstractCapability
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

from vxbot.rsi.checklist import run_l0
from vxbot.rsi.domains import DomainPlugin, generic_fallback, load_domain

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext
    from pydantic_ai.tools import RunContext

    from vxbot.deps import AgentDeps

DEGRADE_PREFIX = "⚠️ 未通过自评门（降级标注，数据未改动）："

# L1/L2 同步阻塞调用（judge/refine，内含同步 HTTP）的总超时：
# 到点按打回处理（绝不静默通过），事件循环与其它会话不受影响（issue #27）
JUDGE_CALL_TIMEOUT = 90.0

# judge/refine 线程调用的进程级并发上限：多会话同时过门时排队，避免打满线程池
_BLOCK_GATE = asyncio.Semaphore(4)


async def _call_blocking(fn: Callable[..., Any], *args: Any) -> Any:
    """把同步阻塞调用移入线程池执行（不冻结事件循环），并限时兜底（issue #27）。

    超时抛 ``TimeoutError``，由调用方按「不静默通过」语义处理；
    ``to_thread`` 的线程会随底层 HTTP 超时自行结束，结果仅被丢弃。
    """
    async with _BLOCK_GATE:
        return await asyncio.wait_for(asyncio.to_thread(fn, *args), timeout=JUDGE_CALL_TIMEOUT)


#: L1 裁判签名：(产出文本, 领域插件) -> (是否通过, 具体问题)
JudgeFn = Callable[[str, DomainPlugin], tuple[bool, str]]
#: L2 精修签名：(产出文本, 具体问题) -> 修稿文本
RefineFn = Callable[[str, str], str]


class SelfCritique(AbstractCapability[Any]):
    """产出自评门：对最终文本产出执行 L0（+ 可选 L1/L2）。

    Parameters
    ----------
    domain:
        领域插件名（如 ``trade``）；空串走 ``generic_fallback`` 通用清单。
    judge_fn / refine_fn:
        L1/L2 注入点（独立会话调用）；None 表示该层未接线，
        按降级语义处理（绝不静默通过、绝不编造内容）。
    """

    def __init__(
        self,
        *,
        domain: str = "",
        judge_fn: JudgeFn | None = None,
        refine_fn: RefineFn | None = None,
        require_sources: bool = False,
        max_retry: int = 1,
    ) -> None:
        self.domain = domain
        self.judge_fn = judge_fn
        self.refine_fn = refine_fn
        self.require_sources = require_sources
        self.max_retry = max_retry
        self.stats: dict[str, int] = {"checked": 0, "gated": 0, "degraded": 0}
        self._streak = 0

    async def for_run(self, ctx: Any) -> SelfCritique:
        """每次 run 一份实例（_streak 按 run 隔离）；stats 保留共享引用以累计进程级计数。

        签名对齐 pydantic-ai ``AbstractCapability.for_run(ctx)``（async，带 run 上下文）。
        """
        clone = SelfCritique(
            domain=self.domain,
            judge_fn=self.judge_fn,
            refine_fn=self.refine_fn,
            require_sources=self.require_sources,
            max_retry=self.max_retry,
        )
        clone.stats = self.stats
        return clone

    def _plugin(self) -> DomainPlugin:
        return load_domain(self.domain) or generic_fallback()

    def _run_l0(self, text: str, plugin: DomainPlugin) -> list[str]:
        result = run_l0(
            text,
            require_sources=self.require_sources,
            domain=self.domain,
            required_sections=tuple(plugin.checklist.get("required_sections", ())),
        )
        return [] if result.passed else result.failures

    async def after_model_request(
        self,
        ctx: RunContext[AgentDeps],
        *,
        request_context: ModelRequestContext,
        response: ModelResponse,
    ) -> ModelResponse:
        # 中间工具调用不是最终产出，不判
        if any(isinstance(p, ToolCallPart) for p in response.parts):
            return response

        text = "".join(p.content for p in response.parts if isinstance(p, TextPart)).strip()
        if not text:
            return response

        self.stats["checked"] += 1
        plugin = self._plugin()
        failed = self._run_l0(text, plugin)

        # L1 独立裁判（可选层）：同步 HTTP 移入线程池，超时按打回处理（不静默通过）
        if not failed and self.judge_fn is not None:
            try:
                ok, why = await _call_blocking(self.judge_fn, text, plugin)
            except TimeoutError:
                ok, why = False, f"L1裁判超时({JUDGE_CALL_TIMEOUT:.0f}s)，不静默通过"
            if not ok:
                failed = [f"L1裁判打回: {why}" if why else "L1裁判打回"]

        if not failed:
            self._streak = 0
            return response

        self.stats["gated"] += 1
        self._streak += 1

        # L2 精修（可选层）：按判改稿后重判 L0，过了才采纳（同步调用同样移出事件循环）
        if self.refine_fn is not None:
            try:
                fixed = await _call_blocking(self.refine_fn, text, "；".join(failed))
            except TimeoutError:
                fixed = None  # 精修超时：按精修失败处理，走原有打回/降级路径
            if fixed and not self._run_l0(fixed, plugin):
                self._streak = 0
                return self._replace_text(response, fixed)

        # 首次未过 → 发回模型重做（带具体失败项）
        if self._streak <= self.max_retry:
            raise ModelRetry("自评门未通过，请修正后重新输出完整产出。失败项：" + "；".join(failed))

        # 二次仍未过 → 降级标注放行（宁可标注、不改数据）
        self.stats["degraded"] += 1
        self._streak = 0
        return self._replace_text(response, DEGRADE_PREFIX + "；".join(failed) + "\n\n" + text)

    @staticmethod
    def _replace_text(response: ModelResponse, text: str) -> ModelResponse:
        new_parts: list[Any] = []
        replaced = False
        for part in response.parts:
            if not replaced and isinstance(part, TextPart) and part.content:
                new_parts.append(TextPart(content=text))
                replaced = True
            else:
                new_parts.append(part)
        if not replaced:
            new_parts.append(TextPart(content=text))
        return replace(response, parts=new_parts)
