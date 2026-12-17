"""Agent 编排：steer 语义、用户内容构建、pydantic-ai 运行与结果收口。

v0.5.0 起循环由 pydantic-ai 驱动（见 pai.VxHarness 的钩子语义与
docs/v0.5.0-upgrade-plan.md）；本模块负责任务级编排：会话恢复/落盘、
steer 队列、附件内容构建、步数/计费页脚。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from pydantic_ai import capture_run_conversation
from pydantic_ai._conversation_marks import mark_stored
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.exceptions import (
    ModelAPIError,
    ModelHTTPError,
    ModelRequestRejectedError,
    UsageLimitExceeded,
)
from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart, repair_messages
from pydantic_ai.usage import RunUsage, UsageLimits

from ..config import Config
from . import compaction
from .memory.session import SQLiteConversationStore, load_latest, task_key
from .pai import EMPTY_LIMIT, EMPTY_NUDGE, TRUNCATION_NUDGE, AgentDeps, EmptyReplyExceeded, build_agent

logger = logging.getLogger(__name__)


class Steer:
    """运行中任务的对话补充：run_agent 每轮模型请求前消费，追加为 user 消息（steer 语义）。

    存储完整消息对象：drain 标记已并入（consumed）；收尾时 take_pending 提取
    未消费的补充（race 窗口），由调度器转成新任务，消息不会丢失。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: list[Any] = []
        self.consumed: list[Any] = []

    def add(self, item: Any) -> None:
        with self._lock:
            self._pending.append(item)

    def drain(self) -> list[Any]:
        with self._lock:
            pending, self._pending = self._pending, []
        self.consumed.extend(pending)
        return pending

    def take_pending(self) -> list[Any]:
        with self._lock:
            pending, self._pending = self._pending, []
        return pending


def build_user_content(task: str, attachments: list | None = None) -> str | list[Any]:
    """图片附件以 BinaryContent 视觉内容随消息传给模型；文件只在 task 文本里带路径。"""
    images = [ref for ref in (attachments or []) if getattr(ref, "kind", "") == "image"]
    if not images:
        return task
    parts: list[Any] = [task]
    for ref in images:
        try:
            data = Path(ref.path).read_bytes()
        except OSError:  # pragma: no cover - 落盘文件不可读
            continue
        parts.append(BinaryContent(data=data, media_type=getattr(ref, "mime", None) or "image/png"))
    return parts


def steer_user_content(msg: Any) -> UserPromptPart:
    """把 steer 消息转成 user 消息：文本 + 附件引用（图片仍以视觉内容进入对话）。"""
    if isinstance(msg, UserPromptPart):
        return msg
    if isinstance(msg, (str, list)):
        return UserPromptPart(content=msg)
    text = str(getattr(msg, "text", "") or "")
    attachments = getattr(msg, "attachments", None)
    lines = [text or "（补充消息，无文字内容）"]
    for ref in attachments or []:
        label = "图片" if ref.kind == "image" else "文件"
        lines.append(f"[{label}] {ref.path}（{ref.filename}）")
    return UserPromptPart(content=build_user_content("\n".join(lines), attachments))


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, kind):
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def _is_compaction_assertion(exc: BaseException) -> bool:
    """是否为 pydantic-ai 压缩结果校验断言（issue #12）：本地算法问题，非模型/网关错误。

    框架 `_check_compaction_result` 抛的 UserError 消息含 CompactionResult/part 特征。
    """
    seen = 0
    while exc is not None and seen < 10:
        msg = str(exc)
        if "CompactionResult" in msg or "compacted by" in msg:
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


async def _save_captured(
    store: SQLiteConversationStore, captured, scope: str, prior_usage: RunUsage | None = None
) -> None:
    """失败路径保底：把已产生的回合 append 落盘，同任务复跑可续。"""
    conv = getattr(captured, "conversation", None)
    if conv is None or not conv.messages:  # pragma: no cover - 空会话防御
        return
    if prior_usage is not None:
        conv.usage.incr(prior_usage)  # 恢复跨 run 累计统计
    try:
        await store.save(conv, scope=scope)
    except Exception as exc:  # pragma: no cover - 落盘失败不影响诊断返回
        logger.warning(f"会话保底落盘失败：{type(exc).__name__}: {exc}")


async def run_agent(
    task: str,
    cfg: Config,
    on_progress=None,
    attachments: list | None = None,
    steer: Steer | None = None,
    model: Any = None,
    im: Any = None,
    scope: str | None = None,
) -> str:
    # 会话 scope：调用方给定（IM 按 chat 续接，追问带上文）；缺省按任务文本哈希（--once 一次性任务）
    scope = scope or task_key(task)
    deps = AgentDeps(cfg=cfg, on_progress=on_progress, steer=steer, model=model, im=im, scope=scope)
    deps.stream_mode = True  # 流式：pai 的 ModelRetry nudge 由 core 重跑替代（issue #16）
    store = SQLiteConversationStore(Path(cfg.state_dir) / "sessions.db")
    deps.store = store
    agent = build_agent(cfg, model=model)
    try:
        conversation = await load_latest(store, scope)
        if conversation is not None:
            # 失败保底落盘的历史可能以未闭环的工具调用结尾；带新 prompt 续跑前先修复
            # （框架会拒绝「history contains unprocessed tool calls」+ 新 user prompt 的组合）
            idx = conversation.new_message_index
            conversation = dataclasses.replace(conversation, messages=repair_messages(list(conversation.messages)))
            mark_stored(conversation, list(conversation.messages[: idx or 0]))
        # conversation.usage 是跨 run 的累计值。直接带入会让 UsageLimits(request_limit=max_steps)
        # 把历史请求也算成本任务的步数：长会话累计到 1000 后每个新任务都立即「已达最大步数」（v0.7.8 重构回归）。
        # 因此本次 run 用零起点，跑完再把累计值加回记录，统计口径不变。
        prior_usage = conversation.usage if conversation is not None else None
        if conversation is not None:
            conversation = dataclasses.replace(conversation, usage=RunUsage())

        # capture_run_conversation 只捕获其内的第一次 run；nudge 重跑在循环内各自捕获，
        # 保证异常路径落盘的是「当轮」的完整会话（issue #16）。
        nudges = 0
        degrade_stage = 0
        transport_retries = 0
        saved_len = 0
        saved_revision = None
        while True:
            prompt = build_user_content(task, attachments) if nudges == 0 else None
            with capture_run_conversation() as captured:
                try:
                    iter_rc = agent.iter(
                        prompt,
                        deps=deps,
                        conversation=conversation,
                        usage_limits=UsageLimits(request_limit=cfg.max_steps),
                    )
                    if not hasattr(iter_rc, "__aenter__"):
                        # capture_run_conversation 的包装 agent 下，iter 是裸 async generator
                        @contextlib.asynccontextmanager
                        async def _cm(gen):
                            try:
                                async for _run in gen:
                                    yield _run
                            finally:
                                await gen.aclose()

                        iter_rc = _cm(iter_rc)
                    # run_stream 会把「第一个文本输出」当最终结果并停止图执行：模型叙述的同时发起
                    # 工具调用时（finish_reason=tool_calls + 文本），run 直接以中间叙述收尾
                    # （2026-12-17 天气任务）。改用 iter 跑完整个图，每个模型响应节点内部做流式广播。
                    async with iter_rc as run:
                        async for node in run:
                            if not agent.is_model_request_node(node):
                                continue
                            async with node.stream(run.ctx) as streamed:
                                async for partial in streamed.stream_text(debounce_by=1.0):
                                    if on_progress is not None and partial:
                                        try:
                                            on_progress({"phase": "streaming", "partial": partial})
                                        except Exception:  # 进度广播失败不影响主流程
                                            logger.debug("streaming progress 回调失败", exc_info=True)
                                # 不能用 get_output()：工具调用响应没有 final_result_event 会抛
                                # UnexpectedModelBehavior；drain 把本响应事件流收口即可，图继续走
                                await streamed.drain()
                            # mimocode-parity：每个模型响应收口后即落盘（kill 不丢中间轮）。
                            # prior_usage 只在最终落盘时补累计， interim 不加防重复累计。
                            # run 进行中 captured.conversation 每次读都是新快照（revision=None），
                            # 与已存记录冲突时以库内记录为基底 rebase 后重存。
                            try:
                                conv_saved = captured.conversation
                                if conv_saved is not None and conv_saved.messages:
                                    try:
                                        await store.save(conv_saved, scope=scope)
                                        saved_len = len(conv_saved.messages)
                                        saved_revision = conv_saved.revision
                                    except ConversationConflict:
                                        loaded = await store.load(conv_saved.conversation_id, scope=scope)
                                        if loaded is not None:
                                            merged = dataclasses.replace(
                                                loaded, messages=repair_messages(list(conv_saved.messages))
                                            )
                                            await store.save(merged, scope=scope)
                                            saved_len = len(merged.messages)
                                            saved_revision = merged.revision
                            except sqlite3.OperationalError as exc:
                                logger.warning(f"逐响应落盘失败：{type(exc).__name__}: {exc}")
                    result = run.result
                except (ModelHTTPError, ModelRequestRejectedError) as exc:
                    # mimocode-parity：provider-overflow 被动降级链（strip media→shrink→截断）
                    body = str(getattr(exc, "body", "") or exc)
                    if degrade_stage >= 2 or not (
                        "exceeds max length" in body or "context length" in body or "1261" in body
                    ):
                        await _save_captured(store, captured, scope, prior_usage)
                        logger.error(f"LLM 调用终止：{type(exc).__name__}: {exc}")
                        return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
                    degrade_stage += 1
                    logger.warning("prompt 超限，降级重试第 %d 阶段", degrade_stage)
                    base_conv = conversation if conversation is not None else getattr(captured, "conversation", None)
                    if base_conv is None:
                        await _save_captured(store, captured, scope, prior_usage)
                        return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
                    conversation = dataclasses.replace(
                        base_conv,
                        usage=RunUsage(),
                        revision=saved_revision if saved_revision else base_conv.revision,
                        messages=compaction.degrade_history(list(base_conv.messages), degrade_stage),
                    )
                    if saved_len:
                        mark_stored(conversation, list(conversation.messages[:saved_len]))
                    continue
                except UsageLimitExceeded:
                    await _save_captured(store, captured, scope, prior_usage)  # pragma: no cover - 达到步数上限
                    return f"已达最大步数 {cfg.max_steps}，任务未完成。"
                except Exception as exc:
                    await _save_captured(store, captured, scope, prior_usage)
                    # 传输层中断（连接被掐断/流错误）是瞬时故障：以库内已落盘历史为基底重试
                    if (
                        isinstance(exc, ModelAPIError)
                        and transport_retries < 2
                        and not isinstance(exc, (ModelHTTPError, ModelRequestRejectedError))
                    ):
                        transport_retries += 1
                        logger.warning(
                            "LLM 传输中断（第 %d 次），%.0fs 后重试：%s",
                            transport_retries,
                            2**transport_retries,
                            exc,
                        )
                        await asyncio.sleep(2**transport_retries)
                        base_conv = getattr(captured, "conversation", None) or conversation
                        if base_conv is not None:
                            conversation = base_conv
                            if saved_len:
                                mark_stored(conversation, list(conversation.messages[:saved_len]))
                        continue
                    if _caused_by(exc, EmptyReplyExceeded):
                        return f"模型连续 {EMPTY_LIMIT} 轮空回复，任务未完成。"
                    if _is_compaction_assertion(exc):
                        # issue #12：压缩算法断言失败不是网关/模型问题，文案要区分排障方向
                        logger.error(f"上下文压缩算法断言失败：{type(exc).__name__}: {exc}")
                        return (
                            f"上下文压缩算法错误（本地断言失败，非模型/网关问题）：{type(exc).__name__}: {exc}\n"
                            "原始历史已保留在会话库，可用 bot-cli session-search 检索；请把本条消息反馈给维护者。"
                        )
                    logger.error(f"LLM 调用终止：{type(exc).__name__}: {exc}")
                    return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
                except BaseException:
                    # 取消/中断（CancelledError 不是 Exception）：保底落盘后原样抛出
                    await _save_captured(store, captured, scope, prior_usage)
                    raise

            # run_stream 下 ModelRetry 不可用：空回复/截断由 core 追加 nudge 消息重跑
            text_out = str(result.output or "").strip()
            if (text_out and not deps.truncated_last) or nudges >= EMPTY_LIMIT:
                break
            nudges += 1
            deps.truncated_last = False
            nudge = EMPTY_NUDGE if not text_out else TRUNCATION_NUDGE
            # 以本次 run 的结果会话为基底重跑（usage 清零防步数跨任务累计；user_prompt=None 防任务重复入历史）
            conversation = dataclasses.replace(
                result.conversation,
                usage=RunUsage(),
                revision=saved_revision if saved_revision else result.conversation.revision,
                messages=list(result.conversation.messages) + [ModelRequest(parts=[UserPromptPart(content=nudge)])],
            )
            if saved_len:
                mark_stored(conversation, list(conversation.messages[:saved_len]))

        try:
            final_conv = result.conversation
            if saved_len:
                mark_stored(final_conv, list(final_conv.messages[:saved_len]))
                final_conv.revision = saved_revision
            if prior_usage is not None:
                final_conv.usage.incr(prior_usage)  # 恢复跨 run 累计统计
            await store.save(final_conv, scope=scope)
        except (ConversationConflict, sqlite3.OperationalError) as exc:
            # 同一 scope 并发写入 / 数据库忙：结果仍返回给用户，只是不写入历史，
            # 不能让它冒泡成「任务执行异常」把成功的结果吃掉。
            logger.warning(f"会话保存失败：{type(exc).__name__}: {exc}")
            return f"{result.output}\n\n[警告] 会话保存失败（并发冲突或数据库忙），本次结果未写入历史。"
    finally:
        store.close()
    footer = (
        f"————————————\n已完成，共 {deps.step} 步，"
        f"{(time.monotonic() - deps.started) / 60:.1f} 分钟，"
        f"tokens: 输入 {deps.input_tokens / 10_000:.2f} 万，"
        f"缓存 {deps.cached_tokens / 10_000:.2f} 万，"
        f"输出 {deps.output_tokens / 10_000:.2f} 万"
    )
    return f"{result.output}\n\n{footer}"
