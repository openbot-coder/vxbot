"""v0.5.0 pydantic-ai 适配层：Agent 构造、VxHarness 能力（steer/nudge/进度/计费）。

方案见 docs/v0.5.0-upgrade-plan.md §4。run_agent 编排在 agent.core，本模块只管
框架接线：类型化 bash 工具、before/after_model_request 钩子承接 v0.4 循环语义。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, Field, SkipValidation
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.capabilities import AbstractCapability, CompactionRequest, CompactionResult, CompactionThreshold
from pydantic_ai.messages import ModelResponse, TextPart, ThinkingPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from ..config import Config
from .compaction import make_compaction_result
from .session import memory_message
from .tools import SHELL_BASH, SHELL_CMD, SHELL_POWERSHELL, resolve_shell, run_command

logger = logging.getLogger(__name__)

SHELL_HINTS = {
    SHELL_BASH: "要执行的 bash 命令（支持管道、&&、head/grep/tail 等常用语法）。",
    SHELL_CMD: "要执行的 cmd 命令（用 & 串联多条；没有 POSIX 工具，用 dir / findstr 等替代）。",
    SHELL_POWERSHELL: "要执行的 PowerShell 命令（支持管道与 cmdlet；不要写 bash 语法）。",
}

EMPTY_LIMIT = 3
EMPTY_NUDGE = (
    "上一轮你既没有输出任何文字，也没有调用工具。不要留空："
    "如果需要继续，请调用 bash；如果任务已完成，请直接给出简短的最终答复。"
)
TRUNCATION_NUDGE = "[harness] 上一条输出达到长度上限被截断，请从中断处继续，不要重复已输出的内容。"

class EmptyReplyExceeded(Exception):
    """模型连续空回复超过上限，任务终止（run_agent 转成诊断文本）。"""

class AgentDeps(BaseModel):
    """注入工具/钩子的运行依赖：配置、进度回调、steer 队列与计费状态。

    cfg 用 SkipValidation：静态标注 Config，运行时兼容测试替身（SimpleNamespace）。
    """

    cfg: SkipValidation[Config]
    on_progress: Any = None
    steer: Any = None
    mem_path: Path | None = None
    started: float = Field(default_factory=time.monotonic)
    step: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    empty_replies: int = 0
    last_tool: dict[str, str] = Field(default_factory=dict)
    last_thinking: str = ""

def notify_progress(callback, **event: Any) -> None:
    """把进度事件交给回调；回调出错不能影响 Agent 主循环。"""
    if callback is None:
        return
    try:
        callback(event)
    except Exception as exc:  # pragma: no cover - 回调异常隔离
        logger.warning(f"进度回调异常：{type(exc).__name__}: {exc}")

def status_line(step: int, chars: int, started: float) -> str:
    return f"[harness] turn {step} | context {chars:,} chars | {(time.monotonic() - started) / 60:.1f} min elapsed"

class VxHarness(AbstractCapability[Any]):
    """v0.4 循环语义的框架挂点：steer 注入、状态行、空回复/截断 nudge、进度与计费。

    - steer：每轮模型请求前 drain 队列，以 user 消息 enqueue 进本次请求；
    - nudge：空回复/截断用 ModelRetry 退回模型（框架以 retry feedback 送达）；
    - 进度：waiting_model 在此上报，工具进度由 bash 工具内部上报；
    - 计费：after_model_request 累计 input/cached/output tokens。
    """

    async def before_model_request(
        self, ctx: RunContext[AgentDeps], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        deps = ctx.deps
        deps.step += 1
        for extra in deps.steer.drain() if deps.steer is not None else []:
            from .core import steer_user_content  # 延迟导入避免环

            ctx.enqueue(steer_user_content(extra))
        if deps.step > 1:
            chars = sum(len(str(m)) for m in ctx.messages)
            ctx.enqueue(status_line(deps.step - 1, chars, deps.started))
        notify_progress(
            deps.on_progress,
            phase="waiting_model",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            thinking=deps.last_thinking,
            **deps.last_tool,
        )
        return request_context

    async def after_model_request(
        self, ctx: RunContext[AgentDeps], *, request_context: ModelRequestContext, response: ModelResponse
    ) -> ModelResponse:
        deps = ctx.deps
        usage = response.usage
        deps.input_tokens += int(usage.input_tokens or 0)
        deps.cached_tokens += int(usage.cache_read_tokens or 0)
        deps.output_tokens += int(usage.output_tokens or 0)
        calls = [p for p in response.parts if isinstance(p, ToolCallPart)]
        text = "".join(p.content for p in response.parts if isinstance(p, TextPart)).strip()
        thinking = "".join(p.content for p in response.parts if isinstance(p, ThinkingPart)).strip()
        if thinking:
            deps.last_thinking = thinking
        if not calls and not text:
            deps.empty_replies += 1
            logger.warning(f"[harness] 模型空回复 {deps.empty_replies}/{EMPTY_LIMIT}（finish_reason={response.finish_reason}）")
            if deps.empty_replies >= EMPTY_LIMIT:
                raise EmptyReplyExceeded(f"模型连续 {EMPTY_LIMIT} 轮空回复")
            notify_progress(
                deps.on_progress,
                phase="empty_retry",
                turn=deps.step,
                input_tokens=deps.input_tokens,
                cached_tokens=deps.cached_tokens,
                output_tokens=deps.output_tokens,
                description=f"模型空回复 {deps.empty_replies}/{EMPTY_LIMIT}，已提示重试",
            )
            raise ModelRetry(EMPTY_NUDGE)
        if not calls and response.finish_reason == "length":
            logger.debug("[harness] 输出被截断（finish_reason=length），提示模型继续")
            notify_progress(
                deps.on_progress,
                phase="truncated_retry",
                turn=deps.step,
                description="输出被截断，已提示继续",
            )
            raise ModelRetry(TRUNCATION_NUDGE)
        deps.empty_replies = 0
        return response

    async def compact_history(self, ctx: RunContext[AgentDeps], request: CompactionRequest) -> CompactionResult | None:
        """自写裁剪：保头尾 + CompactionPart 摘要（CompactionThreshold 触发后由框架调用）。"""
        limit = max(4000, ctx.deps.cfg.output_limit * 3)
        mem = memory_message(ctx.deps.mem_path) if ctx.deps.mem_path else None
        return make_compaction_result(request, limit, extra=mem)

def build_model(cfg: Config):
    """按 provider_name 分发：anthropic / google 走原生 SDK，其余按 OpenAI 兼容端点。

    未知名（deepseek、moonshot、vLLM 等）保持 v0.4 行为走 OpenAI 兼容路径。
    """
    name = str(getattr(cfg, "provider_name", "") or "openai").strip().lower()
    if name == "anthropic":
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        return AnthropicModel(cfg.model, provider=AnthropicProvider(api_key=cfg.api_key, base_url=cfg.base_url))
    if name in ("google", "gemini"):
        from pydantic_ai.models.google import GoogleModel
        from pydantic_ai.providers.google import GoogleProvider

        return GoogleModel(cfg.model, provider=GoogleProvider(api_key=cfg.api_key, base_url=cfg.base_url))
    provider = OpenAIProvider(base_url=cfg.base_url, api_key=cfg.api_key)
    return OpenAIChatModel(cfg.model, provider=provider)

def build_instructions(shell: str, mem_path: Path | None = None) -> str:
    memory_clause = ""
    if mem_path is not None:
        memory_clause = (
            f"\n\n你的记忆文件在 {mem_path}：长任务中把需要跨多轮保留的关键事实（目标、决定、"
            "已完成到哪一步）用 bash 追加写进去；上下文被裁剪时框架会把它注入回来，但它不会"
            "自己出现——重要结论请随手记，需要时自己 cat 查看。\n"
        )
    return f"""你是一个编码 Agent，运行在容器内的最小框架中。
框架把当前对话发给模型，执行你调用的 bash 工具，并把输出作为工具结果（tool 消息）追加回对话。其余都不替你决定：如何拆解任务、如何使用上下文、如何安排步骤，全部由你自己管理。以最高的效率和准确度完成任务，尽力做到最好。

可用工具只有一个：bash。每次调用必须同时给出：
- command：{SHELL_HINTS[shell]}在当前工作目录运行，返回合并的 stdout/stderr 与退出码；
- description：一句简短的中文说明（5–10 字），说明这一步要做什么，不要复述命令。人会读它，模型也会用它显示进度。

命令和输出都要精简（例如用 head、grep、tail 截取）：每条工具结果都会留在上下文中并持续占用空间。收到结果后继续下一步。
{memory_clause}
任务完成时不要调用工具，直接用文本回复（这是结束信号）。完成时说明产出了什么、放在哪里。"""

def build_agent(cfg: Config, model: Any = None, mem_path: Path | None = None) -> Agent[AgentDeps, str]:
    shell = resolve_shell(cfg)
    fraction = float(getattr(cfg, "compaction_fraction", 0) or 0.85)
    window = int(getattr(cfg, "context_window", 0) or 100_000_000)
    agent: Agent[AgentDeps, str] = Agent(
        model or build_model(cfg),
        instructions=build_instructions(shell, mem_path),
        deps_type=AgentDeps,
        # CompactionThreshold 只负责按上下文占比喊裁剪，算法在 VxHarness.compact_history
        # context_window：自定义模型名（如 fast）无 profile 时的窗口，默认 100M tokens
        capabilities=[CompactionThreshold(fraction=fraction, context_window=window), VxHarness()],
        # 空回复/截断 nudge 走 ModelRetry：预算放开到步数上限，真正的上限由
        # UsageLimits(request_limit) 与 VxHarness 的空回复计数负责
        retries={"output": max(EMPTY_LIMIT, int(cfg.max_steps or 1))},
    )

    @agent.tool
    async def bash(ctx: RunContext[AgentDeps], command: str, description: str) -> str:
        """在容器当前工作目录执行 shell 命令，返回合并的 stdout/stderr 和退出码。

        需要长时间运行的任务请自行后台化并写日志，再分步查看。

        Args:
            command: 要执行的 shell 命令。
            description: 一句简短中文说明（5–10 字），说明这一步做什么，不要复述命令。
        """
        deps = ctx.deps
        notify_progress(
            deps.on_progress,
            phase="running_tool",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description=description,
            command=command,
            thinking=deps.last_thinking,
        )
        output_path = Path(deps.cfg.state_dir) / "outputs" / f"{uuid4().hex[:12]}.txt"
        # 放到线程池：长命令不堵事件循环（企微进度/stream 换流仍可推进）
        result = await asyncio.to_thread(run_command, command, deps.cfg, output_path)
        notify_progress(
            deps.on_progress,
            phase="tool_done",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description=description,
            command=command,
            output=result,
            thinking=deps.last_thinking,
        )
        deps.last_tool = {"description": description, "command": command, "output": result}
        return result

    return agent
