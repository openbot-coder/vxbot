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
from pydantic_ai.usage import UsageLimits

from ..config import Config
from . import basic_tools, web_tools
from . import wiki as wiki_mod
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
    model: Any = None  # 子代理复用主代理模型（测试注入 FunctionModel 时尤其重要）
    allow_subagent: bool = True  # 子代理置 False，防止无限递归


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


def build_instructions(shell: str, mem_path: Path | None = None, wiki_enabled: bool = False) -> str:
    memory_clause = ""
    if mem_path is not None:
        memory_clause = (
            f"\n\n你的记忆文件在 {mem_path}：长任务中把需要跨多轮保留的关键事实（目标、决定、"
            "已完成到哪一步）用 bash 追加写进去；上下文被裁剪时框架会把它注入回来，但它不会"
            "自己出现——重要结论请随手记，需要时自己 cat 查看。\n"
        )
    wiki_clause = ""
    if wiki_enabled:
        wiki_clause = (
            "\n\n长期知识库（wiki）已启用，可用三个专用工具：\n"
            "- remember（记住）：把一条可复用知识（事实/决策/教训/实体/用户画像/技能）写入 wiki，"
            "并同步重建关系图；用户明确说「记住」时用 user_profile 类型。工具写入的条目一律 unverified，"
            "人工审核需由维护者直接编辑页面 frontmatter。\n"
            "- recall（回忆）：按关键词召回 wiki 知识，答案带引用路径。\n"
            "- reflex（反思）：体检知识库（孤儿页/断链/过期/矛盾候选）。\n"
            "这些工具会自动同步 index.md/log.md/graph.json，不要自己手写索引；不要把密钥/token 写进 wiki。\n"
        )
    bash_clause = (
        f"可用工具：bash。每次调用必须同时给出：\n"
        f"- command：{SHELL_HINTS[shell]}在当前工作目录运行，返回合并的 stdout/stderr 与退出码；\n"
        "- description：一句简短的中文说明（5–10 字），说明这一步要做什么，不要复述命令。\n"
        "\n"
        "另有基础工具（优先于 bash 做文件操作，输出更省上下文）：\n"
        "- ls(path)：列目录；read_file(path, offset, limit)：按行读文件；\n"
        "- glob(pattern, path)：按模式匹配路径；grep(pattern, path, glob_pattern, max_results)：正则搜文件内容；\n"
        "- write_file(path, content)：写文件（原子写）；"
        "str_replace(path, old, new, replace_all)：精确替换字符串。\n"
        "路径相对当前工作目录解析，绝对路径照常可用。\n"
        "\n"
        "联网工具：web_search(query, engine, max_results) 搜索网页（bing 主 / duckduckgo 备，可配代理）；"
        "web_fetch(url) 抓取网页并转 Markdown。\n"
        "subagent(prompt, max_steps) 派发一个独立子任务给子代理（不含 subagent 自身，防递归），返回其最终答复；"
        "适合把可并行的子问题拆出去，不要用它逃避自己该做的判断。\n"
    )
    if wiki_enabled:
        bash_clause += "wiki 专用工具：remember / recall / reflex（见下）。\n"
    return f"""你是一个编码 Agent，运行在容器内的最小框架中。
框架把当前对话发给模型，执行你调用的工具，并把输出作为工具结果（tool 消息）追加回对话。其余都不替你决定：如何拆解任务、如何使用上下文、如何安排步骤，全部由你自己管理。以最高的效率和准确度完成任务，尽力做到最好。

{bash_clause}
命令和输出都要精简（例如用 head、grep、tail 截取）：每条工具结果都会留在上下文中并持续占用空间。收到结果后继续下一步。
{memory_clause}{wiki_clause}
任务完成时不要调用工具，直接用文本回复（这是结束信号）。完成时说明产出了什么、放在哪里。"""


def _wiki_bundle(cfg: Config) -> Path | None:
    """按配置返回 wiki 根目录并按需初始化；未启用返回 None。"""
    if not getattr(cfg, "wiki_enabled", False):
        return None
    raw = str(getattr(cfg, "wiki_dir", "") or "")
    root = Path(raw) if raw else wiki_mod.wiki_root(Path(cfg.state_dir))
    wiki_mod.init_bundle(root)
    return root


def build_agent(
    cfg: Config, model: Any = None, mem_path: Path | None = None, *, allow_subagent: bool = True
) -> Agent[AgentDeps, str]:
    shell = resolve_shell(cfg)
    fraction = float(getattr(cfg, "compaction_fraction", 0) or 0.85)
    window = int(getattr(cfg, "context_window", 0) or 100_000_000)
    wiki_enabled = bool(getattr(cfg, "wiki_enabled", False))
    agent: Agent[AgentDeps, str] = Agent(
        model or build_model(cfg),
        instructions=build_instructions(shell, mem_path, wiki_enabled=wiki_enabled),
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
            child = build_agent(deps.cfg, model=deps.model, allow_subagent=False)
            result = await child.run(
                prompt,
                deps=AgentDeps(cfg=deps.cfg, model=deps.model, allow_subagent=False),
                usage_limits=UsageLimits(request_limit=limit),
            )
        except UsageLimitExceeded:  # pragma: no cover - 子代理步数上限
            return f"子代理已达最大步数 {limit}，任务未完成。"
        except Exception as exc:
            return f"子代理失败：{type(exc).__name__}: {exc}"
        return str(result.output)

    if wiki_enabled:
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
            """记住一条可复用知识：写入 wiki 并重建关系图（自动查重、同步 index/log）。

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
            graph = await asyncio.to_thread(wiki_mod.build_graph, bundle)
            s = graph["stats"]
            action = "新建" if created else "已存在（未改动）"
            return (
                f"[{action}] {path.relative_to(bundle).as_posix()}；graph: "
                f"{s['concepts']} concepts, {s['edges']} edges "
                f"({s['inferred_edges']} inferred), {s['orphans']} orphans"
            )

        @agent.tool
        async def recall(ctx: RunContext[AgentDeps], question: str, top_k: int = 5) -> str:
            """回忆：按关键词召回 wiki 知识，返回带引用路径的页面摘要。"""
            bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
            min_trust = str(getattr(ctx.deps.cfg, "wiki_min_trust", "unverified") or "unverified")
            return await asyncio.to_thread(wiki_mod.format_query, bundle, question, top_k, min_trust)

        @agent.tool
        async def reflex(ctx: RunContext[AgentDeps]) -> str:
            """反思：体检 wiki，返回 ERROR/WARN、孤儿页、断链与过期页。"""
            bundle = await asyncio.to_thread(_wiki_bundle, ctx.deps.cfg)
            report = await asyncio.to_thread(wiki_mod.run_lint, bundle)
            lines = [f"ERROR {e}" for e in report["errors"]] + [f"WARN {w}" for w in report["warns"]]
            lines.append(
                f"lint: {len(report['errors'])} error(s), {len(report['warns'])} warn(s), "
                f"{report['summary']['total_pages']} pages"
            )
            return "\n".join(lines)

    return agent
