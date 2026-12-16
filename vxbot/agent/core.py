"""Agent 编排：steer 语义、用户内容构建、pydantic-ai 运行与结果收口。

v0.5.0 起循环由 pydantic-ai 驱动（见 pai.VxHarness 的钩子语义与
docs/v0.5.0-upgrade-plan.md）；本模块负责任务级编排：会话恢复/落盘、
steer 队列、附件内容构建、步数/计费页脚。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from pydantic_ai import capture_run_conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.messages import BinaryContent, UserPromptPart
from pydantic_ai.usage import UsageLimits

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


async def _save_captured(store: SQLiteConversationStore, captured, scope: str) -> None:
    """失败路径保底：把已产生的回合 append 落盘，同任务复跑可续。"""
    conv = getattr(captured, "conversation", None)
    if conv is None or not conv.messages:  # pragma: no cover - 空会话防御
        return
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
    store = SQLiteConversationStore(Path(cfg.state_dir) / "sessions.db")
    deps.store = store
    agent = build_agent(cfg, model=model)
    try:
        conversation = await load_latest(store, scope)

        with capture_run_conversation() as captured:
            try:
                result = await agent.run(
                    build_user_content(task, attachments),
                    deps=deps,
                    conversation=conversation,
                    usage_limits=UsageLimits(request_limit=cfg.max_steps),
                )
            except UsageLimitExceeded:
                await _save_captured(store, captured, scope)  # pragma: no cover - 达到步数上限
                return f"已达最大步数 {cfg.max_steps}，任务未完成。"
            except Exception as exc:
                await _save_captured(store, captured, scope)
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
                await _save_captured(store, captured, scope)
                raise

        try:
            await store.save(result, scope=scope)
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
