"""Agent 编排：steer 语义、用户内容构建、pydantic-ai 运行与结果收口。

v0.5.0 起循环由 pydantic-ai 驱动（见 pai.VxHarness 的钩子语义与
docs/v0.5.0-upgrade-plan.md）；本模块负责任务级编排：会话恢复/落盘、
steer 队列、附件内容构建、步数/计费页脚。
"""

from __future__ import annotations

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
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import (
    BinaryContent,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    UserPromptPart,
    post_compaction_window,
)
from pydantic_ai.usage import RunUsage, UsageLimits

from ..config import Config
from .memory.session import SQLiteConversationStore, load_latest, task_key
from .pai import EMPTY_LIMIT, AgentDeps, EmptyReplyExceeded, build_agent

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


def downsample_image(data: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """压到最长边 max_side 的 JPEG，避免原图 base64 撑爆上下文（issue #1）。失败原样返回。"""
    try:
        from io import BytesIO

        from PIL import Image
    except ImportError:  # pragma: no cover - 无 Pillow 时放行原图
        return data
    try:  # pragma: no cover - Pillow 为可选依赖，CI 环境不安装
        img = Image.open(BytesIO(data))
        img.thumbnail((max_side, max_side))
        if img.mode not in ("RGB", "L", "RGBA"):
            img = img.convert("RGB")
        elif img.mode == "RGBA":
            img = img.convert("RGB")
        out = BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()
    except Exception:  # pragma: no cover - 损坏图片
        return data


def build_user_content(task: str, attachments: list | None = None) -> str | list[Any]:
    """图片附件降采样后以 BinaryContent 视觉内容进模型；文件只在 task 文本里带路径。"""
    images = [ref for ref in (attachments or []) if getattr(ref, "kind", "") == "image"]
    if not images:
        return task
    parts: list[Any] = [task]
    for ref in images:
        try:
            raw = Path(ref.path).read_bytes()
        except OSError:  # pragma: no cover - 落盘文件不可读
            continue
        data = downsample_image(raw)
        media_type = "image/jpeg" if data != raw else (getattr(ref, "mime", None) or "image/png")
        parts.append(BinaryContent(data=data, media_type=media_type))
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


def _log_last_run_code_error(conversation: Any) -> None:
    """记录 codemode 沙箱最后一次 Runtime error 明细（工具重试耗尽时异常串只有 max retries）。"""
    try:
        messages = (
            conversation
            if isinstance(conversation, (list, tuple))
            else getattr(conversation, "messages", ()) or ()
        )
        for msg in reversed(messages):
            for part in reversed(getattr(msg, "parts", ()) or ()):
                if getattr(part, "tool_name", None) == "run_code":
                    content = getattr(part, "content", None)
                    text = content if isinstance(content, str) else str(content or "")
                    if "Runtime error" in text or "Traceback" in text:
                        logger.error("codemode 沙箱最后一次错误：%s", text[:1200].replace("\n", " | "))
                        return
    except Exception:  # pragma: no cover - 日志增强不影响主流程
        pass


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
    store = SQLiteConversationStore(Path(cfg.state_dir) / "sessions.db")
    deps.store = store
    # 会话级工作模型覆盖：model_prefs[scopes[scope]] > global > config.json active_*。
    # 显式注入 model（测试 / 子代理）时优先用注入值，不读覆盖。
    from .model_prefs import get_override

    override = None if model is not None else get_override(cfg.state_dir, scope)
    agent = build_agent(cfg, model=model, model_override=override)
    try:
        conversation = await load_latest(store, scope)
        # conversation.usage 是跨 run 的累计值。直接带入会让 UsageLimits(request_limit=max_steps)
        # 把历史请求也算成本任务的步数：长会话累计到 1000 后每个新任务都立即"已达最大步数"。
        # 因此本次 run 用零起点，跑完再把累计值加回记录，统计口径不变。
        prior_usage = conversation.usage if conversation is not None else None
        run_conversation = None
        if conversation is not None:
            # 会话库 append-only：load 回来的包含最新 CompactionPart 之前已被摘要掉的旧历史。
            # 那些旧消息不再进模型上下文（模型只该看到压缩窗口），否则会 1.7M token 爆窗或每轮重压。
            window = list(post_compaction_window(conversation.messages))
            run_conversation = dataclasses.replace(conversation, messages=list(window), usage=RunUsage())
            # mark_stored：告知保存逻辑「窗口内这些消息已在库中」，只追加本次新增，不重写旧历史
            mark_stored(run_conversation, run_conversation.messages)

        async def _stream_answer(ctx, events):
            """从 run() 的事件流里提取最终答案的文本增量，逐块 emit 给 IM 通道。

            用 event_stream_handler 而非 run_stream()：保留 run() 的 retry/capability/
            usage/会话保存全部语义（run_stream 不支持 ModelRetry，会让 ReplyGuard 的
            空回复/截断重试失效）。PartDeltaEvent 只出现在最终答案段，工具调用轮次
            不会混入；TextPartDelta.content_delta 即模型吐出的 token 片段。
            """

            def emit(text: str) -> None:
                if not text or deps.on_progress is None:
                    return
                try:
                    deps.on_progress({"phase": "answer_delta", "delta": text})
                except Exception as exc:  # pragma: no cover - 进度回调隔离
                    logger.warning(f"答案流式回调异常：{type(exc).__name__}: {exc}")

            async for event in events:
                # 部分模型把首段文本放在 PartStartEvent（如 FunctionModel），
                # 其余放在 PartDeltaEvent（如 OpenAI）；两处都取，且不会重复。
                if isinstance(event, PartStartEvent):
                    part = getattr(event, "part", None)
                    if isinstance(part, TextPart):
                        emit(part.content)
                elif isinstance(event, PartDeltaEvent):
                    delta = getattr(event, "delta", None)
                    if isinstance(delta, TextPartDelta):
                        emit(delta.content_delta)

        with capture_run_conversation() as captured:
            try:
                result = await agent.run(
                    build_user_content(task, attachments),
                    deps=deps,
                    conversation=run_conversation,
                    usage_limits=UsageLimits(request_limit=cfg.max_steps),
                    event_stream_handler=_stream_answer,
                )
            except UsageLimitExceeded:
                await _save_captured(store, captured, scope, prior_usage)
                return f"已达最大步数 {cfg.max_steps}，任务未完成。"
            except Exception as exc:
                await _save_captured(store, captured, scope, prior_usage)
                if _caused_by(exc, EmptyReplyExceeded):
                    return f"模型连续 {EMPTY_LIMIT} 轮空回复，任务未完成。"
                if _is_compaction_assertion(exc):
                    # issue #12：压缩算法断言失败不是网关/模型问题，文案要区分排障方向
                    logger.error(f"上下文压缩算法断言失败：{type(exc).__name__}: {exc}")
                    return (
                        f"上下文压缩算法错误（本地断言失败，非模型/网关问题）：{type(exc).__name__}: {exc}\n"
                        "原始历史已保留在会话库，可用 bot-cli session-search 检索；请把本条消息反馈给维护者。"
                    )
                _log_last_run_code_error(getattr(captured, "conversation", None) or run_conversation)
                logger.error(f"LLM 调用终止：{type(exc).__name__}: {exc}")
                return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
            except BaseException:
                # 取消/中断（CancelledError 不是 Exception）：保底落盘后原样抛出
                await _save_captured(store, captured, scope, prior_usage)
                raise

        try:
            final_conv = result.conversation
            if prior_usage is not None:
                final_conv.usage.incr(prior_usage)  # 恢复跨 run 累计统计（result.conversation 每次访问是新对象）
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
