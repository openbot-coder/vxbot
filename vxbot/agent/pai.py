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
from pydantic_ai.capabilities import (
    AbstractCapability,
    CompactionRequest,
    CompactionResult,
    ProcessHistory,
)
from pydantic_ai.messages import (
    ModelResponse,
    TextPart,
    ThinkingPart,
    ToolCallPart,
)
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import UsageLimits

from ..config import Config
from . import context as ctx_mod
from .memory import wiki as wiki_mod
from .memory import worklog
from .tools import basic as basic_tools
from .tools import interact
from .tools import web as web_tools
from .tools.shell import SHELL_BASH, SHELL_CMD, SHELL_POWERSHELL, resolve_shell, run_command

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
    started: float = Field(default_factory=time.monotonic)
    step: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    empty_replies: int = 0
    stream_mode: bool = False  # run_stream 下 ModelRetry 不可用，空回复/截断 nudge 由 core 重跑（issue #16）
    truncated_last: bool = False  # 最近一条响应 finish_reason=length
    compaction_failures: int = 0  # 连续压缩自检失败次数（issue #13 P0-3）
    last_tool: dict[str, str] = Field(default_factory=dict)
    last_thinking: str = ""
    model: Any = None  # 子代理复用主代理模型（测试注入 FunctionModel 时尤其重要）
    store: SkipValidation[Any] = None  # 会话存储 recall 时检索 FTS 历史
    im: Any = None  # 出站交互通道（IM 层绑定会话的 WeComChannel）；无 IM 时为 None
    scope: str = ""  # 当前会话 scope，recall 默认只搜本会话
    scheduler: Any = None  # 定时任务插件（由 bus._plugins["scheduler"] 注入）
    allow_subagent: bool = True  # 子代理置 False，防止无限递归


# 上下文层 API（预算/变形/压缩/触发/管线）统一从 vxbot.agent.context 导入
from .context import (  # noqa: E402
    compact_budget,
    estimate_tokens,
    make_compaction_result,
    make_context_processor,
    make_index_injector,  # noqa: F401 再导出：测试与外部从 vxbot.agent.pai 导入
    prepare_for_compact,
    record_stat,
    should_compact,
    summarize_omitted,
    truncate_by_rounds,  # noqa: F401 再导出：同上
    visible_messages,
)

INDEX_MARKER = "[memory-index]"


def notify_progress(callback, **event: Any) -> None:
    """把进度事件交给回调；回调出错不能影响 Agent 主循环。"""
    if callback is None:
        return
    try:
        callback(event)
    except Exception as exc:  # pragma: no cover - 回调异常隔离
        logger.warning(f"进度回调异常：{type(exc).__name__}: {exc}")


def _context_fraction(ctx: RunContext[AgentDeps], deps: AgentDeps) -> float | None:
    """上下文占用率：优先供应商回传，首次响应前用估算回退。"""
    used = ctx.context_window_used
    if used is not None:
        return round(float(used), 4)
    window = int(getattr(deps.cfg, "context_window", 0) or 0)
    if window <= 0:
        return None
    tokens = ctx_mod.estimate_tokens(ctx_mod.visible_messages(ctx.messages))
    return round(min(1.0, tokens / window), 4)


class VxHarness(AbstractCapability[Any]):
    """v0.4 循环语义的框架挂点：steer 注入、空回复/截断 nudge、进度与计费。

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
        # 真实用量兜底触发：CompactionThreshold 的 token 估算可能被 usage 锚点低估，
        # 而 ctx.context_window_used 是供应商回传的 context_tokens/窗口，更可信。
        self._maybe_request_compaction(ctx)
        notify_progress(
            deps.on_progress,
            phase="waiting_model",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            thinking=deps.last_thinking,
            context_fraction=_context_fraction(ctx, deps),
            **deps.last_tool,
        )
        return request_context

    def _maybe_request_compaction(self, ctx: RunContext[AgentDeps]) -> None:
        cfg = ctx.deps.cfg
        window = int(getattr(cfg, "context_window", 0) or 128000)
        fraction = float(getattr(cfg, "compaction_fraction", 0) or 0.85)
        need, reason = should_compact(
            context_window_used=ctx.context_window_used,
            messages=list(ctx.messages),
            window=window,
            fraction=fraction,
        )
        if need:
            logger.info("请求压缩：%s（window=%d fraction=%.2f）", reason, window, fraction)
            ctx.request_compaction(reason="threshold")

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
            logger.warning(
                f"[harness] 模型空回复 {deps.empty_replies}/{EMPTY_LIMIT}（finish_reason={response.finish_reason}）"
            )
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
            if not deps.stream_mode:
                raise ModelRetry(EMPTY_NUDGE)
            return response
        if not calls and response.finish_reason == "length":
            logger.debug("[harness] 输出被截断（finish_reason=length），提示模型继续")
            notify_progress(
                deps.on_progress,
                phase="truncated_retry",
                turn=deps.step,
                description="输出被截断，已提示继续",
            )
            deps.truncated_last = True
            if not deps.stream_mode:
                raise ModelRetry(TRUNCATION_NUDGE)
            return response
        deps.empty_replies = 0
        deps.truncated_last = False
        return response

    async def compact_history(self, ctx: RunContext[AgentDeps], request: CompactionRequest) -> CompactionResult | None:
        """L3 压缩：预算 token 口径；变形只在此边界跑；有进展即采纳；默认事实摘要。"""
        cfg = ctx.deps.cfg
        state_dir = Path(getattr(cfg, "state_dir", "."))
        window = int(getattr(cfg, "context_window", 0) or 128000)
        target = float(getattr(cfg, "compaction_target_fraction", 0) or 0.35)
        limit = compact_budget(window, target)
        notify_progress(ctx.deps.on_progress, phase="compacting", turn=ctx.deps.step, bypass=True)

        # 只压缩模型真正可见的窗口（最新 CompactionPart 之后）：
        # 会话库 append-only，load 回来的压缩前旧消息不算上下文，不能重复压缩它们。
        visible = visible_messages(request.messages)
        before = estimate_tokens(visible)
        # 只在压缩边界做确定性变形（不再每步 clear/clamp）
        prepared = prepare_for_compact(visible)
        kept, _ = ctx_mod.compact_messages(prepared, limit)
        kept_ids = {id(m) for m in kept}
        omitted = [m for m in visible if id(m) not in kept_ids]
        # 摘要默认开启：省略足够时用主模型抽事实，失败回退模板（compaction_summary=False 可关）
        omitted_text = None
        want_summary = bool(getattr(cfg, "compaction_summary", True))
        if want_summary and len(omitted) > 1:
            summary = await summarize_omitted(ctx.agent, omitted)
            record_stat(state_dir, "summary_ok" if summary else "summary_failed")
            if summary:
                omitted_text = summary
            else:
                record_stat(state_dir, "template_fallback")
        elif len(omitted) > 1:
            record_stat(state_dir, "template_fallback")
        result = make_compaction_result(prepared, limit, omitted_text=omitted_text, given=request.messages)
        after = estimate_tokens(result.messages) if result is not None else before

        if result is None or after >= before:
            ctx.deps.compaction_failures += 1
            record_stat(state_dir, "selfcheck_skip")
            logger.warning(
                "压缩未产生净缩减，跳过：omitted=%d before≈%d after≈%d（连续 %d 次）",
                len(omitted),
                before,
                after,
                ctx.deps.compaction_failures,
            )
            force_after = int(getattr(cfg, "compaction_force_prune_after", 0) or 3)
            if ctx.deps.compaction_failures >= force_after:
                forced = make_compaction_result(prepared, limit, given=request.messages)
                record_stat(state_dir, "forced_prune")
                logger.warning("连续压缩无净缩减，强制确定性裁剪")
                ctx.deps.compaction_failures = 0
                result = forced
        else:
            ctx.deps.compaction_failures = 0

        if result is not None:
            record_stat(state_dir, "compacted")
        notify_progress(
            ctx.deps.on_progress,
            phase="compacted",
            turn=ctx.deps.step,
            omitted=len(omitted),
            bypass=True,
        )
        return result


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


def load_workspace_instructions(workdir: Path | None) -> str:
    """读取 workspace 根目录严格大写的 AGENTS.md，整文件注入；不存在/不可读/空则跳过。"""
    if workdir is None:
        return ""
    path = Path(workdir) / "AGENTS.md"
    try:
        # Windows 文件系统大小写不敏感：显式核对条目名，避免误读 agents.md
        if not any(p.name == "AGENTS.md" for p in Path(workdir).iterdir() if p.is_file()):
            return ""
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    if not text.strip():
        return ""
    return (
        "\n\n## 工作区指令（来自 AGENTS.md）\n"
        f"{text.rstrip()}\n"
        "以上为工作区提供的指令；与用户当前任务冲突时，以用户当前任务为准。\n"
    )


def build_instructions(shell: str, workdir: Path | None = None) -> str:
    shell_hint = SHELL_HINTS.get(shell, "")
    workspace_clause = load_workspace_instructions(workdir)
    return f"""你是一个编码 Agent。
框架负责调度模型与工具：执行你调用的工具并把输出作为工具结果回传，自动注入长期记忆索引（memory/index.md）与工作区指令（如存在 AGENTS.md），上下文接近上限时自动裁剪。你负责拆解任务、选择工具、判断何时完成。

工具的参数、用途与限制见各工具定义；命令和输出都要精简（例如用 head、grep、tail 截取）：每条工具结果都会留在上下文中并持续占用空间。收到结果后继续下一步。
bash 提示：{shell_hint}
长期记忆库（memory）：index.md 前 500 行每轮自动注入上下文；需要完整步骤或领域指引时用 use_skill(id) 加载技能全文（例如定时任务用法：use_skill("schedule-jobs")）；记住/回忆/反思用 remember/recall/reflex（见工具定义）。不要把密钥或 token 写进 memory。
任务完成时不要调用工具（这是结束信号）。最终回复客户时遵守回复长度规则：
- 500 字以内：直接用纯文本回复，说明产出了什么、放在哪里。
- 超过 500 字：不要把 HTML 源码贴在消息里。先用 write_file 把完整内容写成 UTF-8 的 .html 文件（保存到工作目录，如 report.html），再用 send_user_file(path="report.html") 把文件发给用户；最终文本回复只写一句简短说明（例如「详细报告已生成为 report.html 并发送给您」）。若当前环境无 IM 通道（send_user_file 返回错误），则在回复里给出文件路径让用户自行取用，不要把 HTML 内容贴进消息。{workspace_clause}"""


def _wiki_bundle(cfg: Config) -> Path:
    """返回 memory 根目录并按需初始化（memory 始终开启）。"""
    raw = str(getattr(cfg, "wiki_dir", "") or "")
    root = Path(raw) if raw else wiki_mod.memory_root(Path(cfg.state_dir))
    wiki_mod.init_bundle(root)
    return root


def build_agent(cfg: Config, model: Any = None, *, allow_subagent: bool = True) -> Agent[AgentDeps, str]:
    shell = resolve_shell(cfg)
    max_rounds = int(getattr(cfg, "max_import_rounds", 100) or 100)
    min_rounds = int(getattr(cfg, "min_keep_rounds", 50) or 50)
    # 触发由 VxHarness 自管（should_compact：真实用量优先 + 估算兜底），
    # 不再挂 CompactionThreshold。ProcessHistory 只做轮次截断 + memory 索引（保 cache）。
    capabilities: list[Any] = [
        VxHarness(),
        ProcessHistory(processor=make_context_processor(_wiki_bundle(cfg), max_rounds, min_rounds)),
    ]

    agent: Agent[AgentDeps, str] = Agent(
        model or build_model(cfg),
        instructions=build_instructions(shell, getattr(cfg, "workdir", None)),
        deps_type=AgentDeps,
        capabilities=capabilities,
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
        # 全量结果写入 WorkLog（压缩后可回读，不必重跑命令）；失败不影响主流程
        meta = await asyncio.to_thread(
            worklog.append_result, Path(deps.cfg.state_dir), deps.scope, "bash", command + "\n" + result
        )
        if "error" not in meta and ("已截断" in result or len(result) > 2000):
            result += f"\n[完整输出已存 WorkLog，id={meta['id']}，可用 read_work_log 回读]"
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

    workdir = Path(getattr(cfg, "workdir", ".") or ".")
    output_limit = int(getattr(cfg, "output_limit", 8000) or 8000)

    @agent.tool
    async def ls(ctx: RunContext[AgentDeps], path: str = ".") -> str:
        """列出目录内容（目录在前、文件在后）。path 相对工作目录解析。"""
        return await asyncio.to_thread(basic_tools.list_dir, path, workdir, output_limit)

    @agent.tool
    async def read_file(ctx: RunContext[AgentDeps], path: str, offset: int = 1, limit: int = 2000) -> str:
        """按行读取文件，行号从 1 开始；大文件用 offset/limit 分段查看。"""
        return await asyncio.to_thread(basic_tools.read_file, path, workdir, offset, limit, output_limit)

    @agent.tool
    async def glob(ctx: RunContext[AgentDeps], pattern: str, path: str = ".") -> str:
        """按 glob 模式匹配路径，支持 `**` 递归。"""
        return await asyncio.to_thread(basic_tools.glob_files, pattern, path, workdir, output_limit)

    @agent.tool
    async def grep(
        ctx: RunContext[AgentDeps],
        pattern: str,
        path: str = ".",
        glob_pattern: str = "*",
        max_results: int = 100,
    ) -> str:
        """按正则搜索文件内容，返回 文件:行号: 内容；path 可为文件或目录。"""
        return await asyncio.to_thread(
            basic_tools.grep_files, pattern, path, workdir, output_limit, glob_pattern, max_results
        )

    @agent.tool
    async def write_file(ctx: RunContext[AgentDeps], path: str, content: str) -> str:
        """把内容写入文件（原子写，自动创建父目录），返回路径与字符数。"""
        return await asyncio.to_thread(basic_tools.write_file, path, content, workdir)

    @agent.tool
    async def str_replace(ctx: RunContext[AgentDeps], path: str, old: str, new: str, replace_all: bool = False) -> str:
        """精确替换文件中的字符串；多处命中且未设 replace_all 时拒绝执行。"""
        return await asyncio.to_thread(basic_tools.str_replace, path, old, new, workdir, replace_all)

    @agent.tool
    async def web_search(ctx: RunContext[AgentDeps], query: str, engine: str = "", max_results: int = 5) -> str:
        """搜索网页（默认 bing，失败回落 duckduckgo）；支持配置代理。"""
        cfg = ctx.deps.cfg
        return await asyncio.to_thread(
            web_tools.web_search,
            query,
            str(getattr(cfg, "web_proxy", "") or ""),
            int(getattr(cfg, "web_timeout", 30) or 30),
            engine or str(getattr(cfg, "web_search_engine", "bing") or "bing"),
            max_results,
            output_limit,
        )

    @agent.tool
    async def web_fetch(ctx: RunContext[AgentDeps], url: str) -> str:
        """抓取 URL 并转 Markdown；带 SSRF 防护与下载/内容长度上限。"""
        cfg = ctx.deps.cfg
        return await asyncio.to_thread(
            web_tools.web_fetch,
            url,
            str(getattr(cfg, "web_proxy", "") or ""),
            int(getattr(cfg, "web_timeout", 30) or 30),
            int(getattr(cfg, "web_max_bytes", 5 * 1024 * 1024) or 5 * 1024 * 1024),
            int(getattr(cfg, "web_max_chars", 20000) or 20000),
            bool(getattr(cfg, "web_allow_local", False)),
            output_limit,
        )

    @agent.tool
    async def subagent(ctx: RunContext[AgentDeps], prompt: str, max_steps: int = 20) -> str:
        """把独立子任务交给子代理执行，返回其最终答复（子代理无 subagent，防递归）。"""
        deps = ctx.deps
        if not deps.allow_subagent:
            return "错误：子代理不可再派发 subagent"
        limit = max(1, min(max_steps, int(getattr(deps.cfg, "subagent_max_steps", 20) or 20)))
        from pydantic_ai.exceptions import UsageLimitExceeded

        try:
            child_model = deps.model or ctx.model
            child = build_agent(deps.cfg, model=child_model, allow_subagent=False)
            result = await child.run(
                prompt,
                deps=AgentDeps(cfg=deps.cfg, model=child_model, allow_subagent=False),
                usage_limits=UsageLimits(request_limit=limit),
            )
        except UsageLimitExceeded:  # pragma: no cover - 子代理步数上限
            return f"子代理已达最大步数 {limit}，任务未完成。"
        except Exception as exc:
            return f"子代理失败：{type(exc).__name__}: {exc}"
        return str(result.output)

    stale_days = int(getattr(cfg, "wiki_stale_days", 90) or 90)

    @agent.tool
    async def remember(
        ctx: RunContext[AgentDeps],
        title: str,
        content: str,
        t: str = "lesson",
        description: str = "",
        tags: list[str] | None = None,
        source: str = "",
        verified_by: str = "",
    ) -> str:
        """记住一条可复用知识：写入 memory 并重建关系图（自动查重、同步 index/log）。

        Args:
            title: 条目标题。
            content: 正文内容。
            t: 类型 fact/decision/lesson/entity/user_profile/skill。
            description: 一句话描述。
            tags: 标签列表。
            source: 原始资料路径（raw/ 下）。
            verified_by: 人工确认者，如 human:用户名。
        """
        bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
        try:
            path, created = await asyncio.to_thread(
                wiki_mod.write_page,
                bundle,
                t,
                title,
                content,
                description=description,
                tags=tags or [],
                source=source,
                verified_by="",  # 不采信模型自报的 human:xxx，人工审核只能由维护者编辑 frontmatter
                stale_days=stale_days,
            )
        except OSError as exc:  # 旁路落盘失败不终止 LLM 主调用（issue #9/#10）
            logger.warning(f"memory 写入失败（不影响主流程）：{type(exc).__name__}: {exc}")
            return f"记忆写入失败（{type(exc).__name__}），本次内容未保存，可稍后重试。"
        try:
            graph = await asyncio.to_thread(wiki_mod.build_graph, bundle)
        except OSError as exc:  # 图重建同样落盘，失败不终止主调用（issue #10）
            logger.warning(f"memory 关系图重建失败（不影响主流程）：{type(exc).__name__}: {exc}")
            return (
                f"[{'新建' if created else '已存在（未改动）'}] {path.relative_to(bundle).as_posix()}；"
                f"关系图重建失败（{type(exc).__name__}），知识已保存，可稍后用 reflex 体检。"
            )
        s = graph["stats"]
        action = "新建" if created else "已存在（未改动）"
        lines = [
            f"[{action}] {path.relative_to(bundle).as_posix()}；graph: "
            f"{s['concepts']} concepts, {s['edges']} edges "
            f"({s['inferred_edges']} inferred), {s['orphans']} orphans"
        ]
        count = wiki_mod.index_line_count(bundle)
        if count >= 450:
            lines.append(
                f"提示：index.md 已有 {count} 行（目标 ≤500），请合并同类条目或缩短描述；"
                "注入上下文时只取前 500 行，正文可用 read_file 读取。"
            )
        return "\n".join(lines)

    @agent.tool
    async def recall(
        ctx: RunContext[AgentDeps], question: str, top_k: int = 5, scope: str = "", all_sessions: bool = False
    ) -> str:
        """回忆：召回 memory 知识 + SQLite 会话历史全文检索（FTS5）。

        默认只搜当前会话（deps.scope）；scope 显式指定或 all_sessions=True 时跨会话召回。
        结果标注来源会话，便于区分本会话与历史会话。
        """
        bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
        min_trust = str(getattr(ctx.deps.cfg, "wiki_min_trust", "unverified") or "unverified")
        wiki_text = await asyncio.to_thread(wiki_mod.format_query, bundle, question, top_k, min_trust)

        store = getattr(ctx.deps, "store", None)
        if store is None:
            return wiki_text
        search_scope = None if all_sessions else (scope or str(getattr(ctx.deps, "scope", "") or ""))
        try:
            hits = await asyncio.to_thread(store.search, question, scope=search_scope or None, limit=top_k)
        except Exception as exc:  # pragma: no cover - 检索失败不打断主流程
            logger.warning(f"会话历史检索失败：{type(exc).__name__}: {exc}")
            return wiki_text
        if not hits:
            return wiki_text
        current = str(getattr(ctx.deps, "scope", "") or "")
        lines = [wiki_text, "", "## 会话历史命中（SQLite FTS）"]
        for hit in hits:
            hit_scope = hit.get("scope") or "?"
            kind = "本会话" if hit_scope == current else "其它会话"
            snippet = " ".join(str(hit.get("snippet") or "").split())[:200]
            lines.append(f"- [{kind}:{hit_scope}] {snippet}")
        return "\n".join(lines)

    @agent.tool
    async def reflex(ctx: RunContext[AgentDeps]) -> str:
        """反思：体检 memory，返回 ERROR/WARN、孤儿页、断链、索引超长与过期页。"""
        bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
        report = await asyncio.to_thread(wiki_mod.run_lint, bundle)
        lines = [f"ERROR {e}" for e in report["errors"]] + [f"WARN {w}" for w in report["warns"]]
        lines.append(
            f"lint: {len(report['errors'])} error(s), {len(report['warns'])} warn(s), "
            f"{report['summary']['total_pages']} pages"
        )
        return "\n".join(lines)

    @agent.tool
    async def use_skill(ctx: RunContext[AgentDeps], id: str) -> str:
        """按 ID 加载一个技能：返回 SKILL 主文档全文与相关资源路径；id 来自 index.md 的技能条目。"""
        bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
        min_trust = str(getattr(ctx.deps.cfg, "wiki_min_trust", "unverified") or "unverified")
        loaded = await asyncio.to_thread(wiki_mod.load_skill, bundle, id, min_trust)

        state_dir = Path(getattr(ctx.deps.cfg, "state_dir", ".") or ".")
        if loaded is None:
            await asyncio.to_thread(wiki_mod.log_skill_usage, state_dir, id, ok=False, reason="not_found_or_denied")
            return f"技能 {id!r} 不存在、信任级别不足或含敏感信息，无法加载。"

        body, resources = loaded
        await asyncio.to_thread(wiki_mod.log_skill_usage, state_dir, id, ok=True)
        lines = [body]
        if resources:
            lines += ["", "相关资源（按需用 read_file 读取）："]
            lines += [f"- {res}" for res in resources]
        return "\n".join(lines)

    @agent.tool
    async def ask_user_question(
        ctx: RunContext[AgentDeps],
        question: str,
        options: list[str] | None = None,
        timeout: float = interact.ASK_TIMEOUT_DEFAULT,
    ) -> str:
        """向用户提问并阻塞等待回答：问题作为独立消息发给用户，收到回复后返回其内容。

        仅企业微信常驻服务可用（其他环境返回错误文本）。需要用户确认方向、补充信息或
        在多个方案间做选择时用；问题要说清背景与要确认的点。等待期间任务暂停，超时返回
        超时说明，由你决定继续还是终止。

        Args:
            question: 要问用户的问题（一句话，含必要背景）。
            options: 可选的候选答案列表（渲染成 1. 2. 3. 编号，用户回复序号或文字都算回答）。
            timeout: 等待回答的秒数（5~3600，超出自动钳制；默认 300）。
        """
        deps = ctx.deps
        notify_progress(
            deps.on_progress,
            phase="running_tool",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description="向用户提问，等待回答",
            command=question,
            thinking=deps.last_thinking,
        )
        answer = await interact.ask(getattr(deps, "im", None), question, options, timeout)
        notify_progress(
            deps.on_progress,
            phase="tool_done",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description="收到用户回答",
            output=answer,
            thinking=deps.last_thinking,
        )
        deps.last_tool = {"description": "向用户提问", "command": question, "output": answer}
        return answer

    @agent.tool
    async def send_user_file(
        ctx: RunContext[AgentDeps],
        path: str,
        kind: str = "auto",
        filename: str = "",
    ) -> str:
        """把工作目录里的文件作为文件（或图片）消息发送给当前用户，返回发送结果。

        仅企业微信常驻服务可用。上限 20MB；png/jpg/jpeg/gif/webp/bmp 后缀默认按图片发送，
        可用 kind 强制指定。产出交付物（报告、数据、图表）后用它发给用户，不要只留在磁盘上。

        Args:
            path: 文件路径（相对工作目录，绝对路径也可用）。
            kind: "auto"（默认，按后缀判断）/"file" / "image"。
            filename: 发给用户时显示的文件名（默认用原文件名）。
        """
        deps = ctx.deps
        notify_progress(
            deps.on_progress,
            phase="running_tool",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description="发送文件给用户",
            command=path,
            thinking=deps.last_thinking,
        )
        result = await interact.send_file(
            getattr(deps, "im", None), path, Path(getattr(deps.cfg, "workdir", ".") or "."), kind, filename
        )
        notify_progress(
            deps.on_progress,
            phase="tool_done",
            turn=deps.step,
            input_tokens=deps.input_tokens,
            cached_tokens=deps.cached_tokens,
            output_tokens=deps.output_tokens,
            description="文件发送完成",
            output=result,
            thinking=deps.last_thinking,
        )
        deps.last_tool = {"description": "发送文件给用户", "command": path, "output": result}
        return result

    @agent.tool
    async def search_work_log(ctx: RunContext[AgentDeps], query: str, top_k: int = 5) -> str:
        """检索本会话的完整工具结果（WorkLog），返回命中记录 id 与摘要。"""
        state_dir = Path(getattr(ctx.deps.cfg, "state_dir", ".") or ".")
        hits = await asyncio.to_thread(worklog.search_work_log, state_dir, ctx.deps.scope, query, top_k)
        if not hits:
            return "WorkLog 中未找到相关内容。"
        return "\n".join(f"- [{h['id']}] ({h['tool']}) {h['snippet']}" for h in hits)

    @agent.tool
    async def read_work_log(ctx: RunContext[AgentDeps], id: str, offset: int = 0, limit: int = 2000) -> str:
        """按 id 分页回读一条完整工具结果（已脱敏）。"""
        state_dir = Path(getattr(ctx.deps.cfg, "state_dir", ".") or ".")
        text = await asyncio.to_thread(worklog.read_work_log, state_dir, ctx.deps.scope, id, offset, limit)
        return text or "未找到该 WorkLog 记录（id 可能属于其它会话）。"

    @agent.tool
    async def compact(ctx: RunContext[AgentDeps], focus: str = "") -> str:
        """主动请求压缩上下文（/compact）；focus 指明需要重点保留的内容。

        压缩在下一轮模型请求前执行；原始历史仍在会话库中，只改发送视图。
        """
        ctx.request_compaction(focus=focus or None)
        notify_progress(ctx.deps.on_progress, phase="compacting", turn=ctx.deps.step, bypass=True)
        return f"已请求压缩上下文{focus and f'，重点保留：{focus}' or ''}；下一轮生效。"

    @agent.tool
    async def schedule_job(
        ctx: RunContext[AgentDeps],
        type: str,
        name: str,
        py_script_path: str,
        kwargs: dict[str, Any],
        mode: str = "prompt",
        on_error: str = "silent",
        remark: str = "",
        start_time: float | None = None,
        end_time: float | None = None,
        target: str = "",
    ) -> str:
        """创建定时任务：到点运行脚本，stdout 按 mode 分派（prompt=交给模型，notify=直接发用户）。"""
        scheduler = ctx.deps.scheduler
        if scheduler is None:
            from ..plugins.scheduler import get_current_scheduler

            scheduler = get_current_scheduler()
        if scheduler is None:
            return "错误：当前会话未启用定时任务插件"
        dest = target or str(getattr(ctx.deps, "scope", "") or "")
        job, err = scheduler.create(
            type,
            name,
            py_script_path,
            kwargs,
            mode=mode,
            on_error=on_error,
            remark=remark,
            start_time=start_time,
            end_time=end_time,
            target=dest,
        )
        if err:
            return f"错误：{err}"
        assert job is not None
        return (
            f"已创建定时任务 id={job.id} name={job.name} type={job.kind} mode={job.mode}；"
            f"用户可用 cancel_schedule(id='{job.id}') 取消。"
        )

    @agent.tool
    async def cancel_schedule(ctx: RunContext[AgentDeps], id: str = "", name: str = "") -> str:
        """取消定时任务：按 id 或 name（二选一）。"""
        scheduler = ctx.deps.scheduler
        if scheduler is None:
            from ..plugins.scheduler import get_current_scheduler

            scheduler = get_current_scheduler()
        if scheduler is None:
            return "错误：当前会话未启用定时任务插件"
        if not id and not name:
            return "错误：需提供 id 或 name"
        if scheduler.cancel(id=id, name=name):
            return f"已取消定时任务 {id or name}"
        return f"未找到定时任务 {id or name}"

    @agent.tool
    async def list_schedules(ctx: RunContext[AgentDeps]) -> str:
        """列出全部定时任务（id/name/type/mode/下次触发/备注）。"""
        scheduler = ctx.deps.scheduler
        if scheduler is None:
            from ..plugins.scheduler import get_current_scheduler

            scheduler = get_current_scheduler()
        if scheduler is None:
            return "错误：当前会话未启用定时任务插件"
        jobs = scheduler.list_jobs()
        if not jobs:
            return "（暂无定时任务）"
        lines = []
        for job in jobs:
            kind_info = job.kwargs.get("at") or job.kwargs.get("seconds") or job.kwargs.get("expr") or ""
            lines.append(
                f"- {job.id} | {job.name} | {job.kind}({kind_info}) | {job.mode} | "
                f"run={job.run_count} | {job.remark or '-'}"
            )
        return "\n".join(lines)

    return agent
