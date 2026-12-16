"""Agent 编排：steer 语义、用户内容构建、pydantic-ai 运行与结果收口。

v0.5.0 起循环由 pydantic-ai 驱动（见 pai.VxHarness 的钩子语义与
docs/v0.5.0-upgrade-plan.md）；本模块负责任务级编排：会话恢复/落盘、
steer 队列、附件内容构建、步数/计费页脚。
"""

from __future__ import annotations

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
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import BinaryContent, ModelRequest, UserPromptPart
from pydantic_ai.usage import RunUsage, UsageLimits

from ..config import Config
from .context import visible_messages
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


def downsample_image(data: bytes, max_side: int = 1280, quality: int = 85) -> bytes:
    """压到最长边 max_side 的 JPEG，避免原图 base64 撑爆上下文（issue #1）。失败原样返回。"""
    try:
        from io import BytesIO

        from PIL import Image
    except ImportError:  # pragma: no cover - 无 Pillow 时放行原图
        return data
    try:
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


async def _save_captured(store: SQLiteConversationStore, captured, scope: str, prior_usage: RunUsage | None = None) -> None:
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
    deps.stream_mode = True  # core 统一走 run_stream，pai 的 ModelRetry nudge 由 core 重跑替代（issue #16）
    store = SQLiteConversationStore(Path(cfg.state_dir) / "sessions.db")
    deps.store = store
    agent = build_agent(cfg, model=model)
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
            window = visible_messages(conversation.messages)
            run_conversation = dataclasses.replace(
                conversation, messages=list(window), usage=RunUsage()
            )
            # mark_stored：告知保存逻辑「窗口内这些消息已在库中」，只追加本次新增，不重写旧历史
            mark_stored(run_conversation, run_conversation.messages)

        with capture_run_conversation() as captured:
            try:
                # 流式调用（issue #16）：aisix 对流式只按 30s 空闲间隔计时、不限总时长；
                # 非流式会撞 120s 总上限（大 prompt 必 504）。get_output() 收口最终输出。
                nudges = 0
                while True:
                    stream_rc = agent.run_stream(
                        build_user_content(task, attachments),
                        deps=deps,
                        conversation=run_conversation,
                        usage_limits=UsageLimits(request_limit=cfg.max_steps),
                    )
                    if not hasattr(stream_rc, "__aenter__"):
                        # capture_run_conversation 的包装 agent 下，run_stream 是裸 async generator
                        @contextlib.asynccontextmanager
                        async def _cm(gen):
                            try:
                                async for _streamed in gen:
                                    yield _streamed
                            finally:
                                await gen.aclose()
                        stream_rc = _cm(stream_rc)
                    async with stream_rc as streamed:
                        # 增量文本经 progress 事件广播（phase=streaming），IM 桥接层负责节流渲染
                        async for partial in streamed.stream_text(debounce_by=1.0):
                            if on_progress is not None and partial:
                                try:
                                    on_progress({"phase": "streaming", "partial": partial})
                                except Exception:  # 进度广播失败不影响主流程
                                    logger.debug("streaming progress 回调失败", exc_info=True)
                        await streamed.get_output()
                        result = streamed.result
                    if run_conversation is None:
                        run_conversation = dataclasses.replace(result.conversation, usage=RunUsage())
                    # run_stream 下 ModelRetry 不可用：空回复/截断由 core 追加 nudge 消息重跑
                    text_out = str(result.output or "").strip()
                    if (text_out and not deps.truncated_last) or nudges >= EMPTY_LIMIT:
                        break
                    nudges += 1
                    deps.truncated_last = False
                    nudge = EMPTY_NUDGE if not text_out else TRUNCATION_NUDGE
                    run_conversation.messages.append(
                        ModelRequest(parts=[UserPromptPart(content=nudge)])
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
