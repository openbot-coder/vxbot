"""企微桥接：官方 SDK 承载连接，这里只做消息路由、并发隔离与流式回复生命周期。"""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import time
from collections import deque
from pathlib import Path
from typing import Any

from aibot import WSClient, WSClientOptions, generate_req_id

from ...bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, TOPIC_IM_MESSAGE, MessageBus
from ...config import Config
from ...util import as_dict, as_list, clip, redact_secrets, sdk_logger
from ..base import IMAdapter, InboundMessage, MediaRef, QuestionBoard, format_answer
from . import outbound
from .outbound import WeComChannel
from .token import WeComTokenManager

logger = logging.getLogger(__name__)


def wecom_text(body: dict) -> str:
    """从消息回调 body 中提取用户文本（text / mixed / voice）。"""
    body = as_dict(body)
    msgtype = body.get("msgtype", "")
    if msgtype == "text":
        return str(as_dict(body.get("text")).get("content", "")).strip()
    if msgtype == "voice":  # pragma: no cover - 语音转文本分支
        return str(as_dict(body.get("voice")).get("content", "")).strip()
    if msgtype == "mixed":  # pragma: no cover - 混合消息分支
        parts = []
        for item in as_list(as_dict(body.get("mixed")).get("msg_item")):
            item = as_dict(item)
            if item.get("msgtype") == "text":
                parts.append(str(as_dict(item.get("text")).get("content", "")))
        return " ".join(parts).strip()
    return ""  # pragma: no cover - 其他消息类型


def wecom_allow_match(allow: str, userid: str) -> bool:
    """allow_from 匹配：空 = 拒绝所有人；* 开放；其余为逗号分隔的 userid 白名单。"""
    raw = (allow or "").strip()
    if not raw:
        return False
    if raw == "*":
        return True
    return userid in {part.strip() for part in raw.split(",") if part.strip()}


MEDIA_KINDS = ("image", "file")
MAX_MEDIA_BYTES = 20 * 1024 * 1024


def sanitize_filename(name: str, fallback: str = "media") -> str:
    """去掉目录成分与危险字符，防止 ../ 穿越或绝对路径落盘。"""
    base = Path(str(name or "").replace("\\", "/")).name.strip().replace("\x00", "")
    return base if base not in ("", ".", "..") else fallback


def guess_mime(filename: str, kind: str) -> str:
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or ("image/png" if kind == "image" else "application/octet-stream")


def extract_media_items(body: dict) -> list[dict]:
    """从消息 body 提取媒体条目（image / file / mixed 里的媒体分片），容忍平台字段差异。"""
    items: list[dict] = []

    def add(kind: str, payload) -> None:
        payload = as_dict(payload)
        url = str(payload.get("url") or "")
        if not url:
            return
        items.append(
            {
                "kind": kind,
                "url": url,
                "aes_key": str(payload.get("aes_key") or payload.get("aeskey") or ""),
                "filename": str(payload.get("file_name") or payload.get("filename") or payload.get("name") or ""),
                "size": int(payload.get("file_size") or payload.get("size") or 0),
            }
        )

    msgtype = str(body.get("msgtype") or "")
    if msgtype in MEDIA_KINDS:
        add(msgtype, body.get(msgtype))
    for part in as_list(as_dict(body.get("mixed")).get("msg_item")):
        part = as_dict(part)
        ptype = str(part.get("msgtype") or "")
        if ptype in MEDIA_KINDS:
            add(ptype, part.get(ptype))
    return items


def wecom_truncate(text: str, limit: int = 20000) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore") + "\n... [回复已截断]"  # pragma: no cover - 超长回复截断


PROGRESS_PHASES = {
    "waiting_model": "等待模型根据上一步结果决定下一步",
    "running_tool": "执行命令",
    "tool_done": "命令执行完成",
    "empty_retry": "模型空回复，提示重试",
    "truncated_retry": "输出被截断，提示继续",
    "steered": "收到补充消息，已并入当前任务",
    "compacting": "正在压缩上下文",
    "compacted": "上下文压缩完成",
}


def format_progress(event: dict[str, Any], started: float) -> str:
    """把 run_agent 的进度事件渲染成一条可读的企微 markdown 摘要。"""
    event = event if isinstance(event, dict) else {}
    phase_key = str(event.get("phase"))
    phase = PROGRESS_PHASES.get(phase_key, "执行中")
    turn = event.get("turn")
    input_tokens = int(event.get("input_tokens") or 0)
    cached_tokens = int(event.get("cached_tokens") or 0)
    output_tokens = int(event.get("output_tokens") or 0)
    minutes = max(0.0, time.monotonic() - started) / 60
    usage = (
        f"tokens: 输入 {input_tokens / 10_000:.2f} 万，"
        f"缓存 {cached_tokens / 10_000:.2f} 万，"
        f"输出 {output_tokens / 10_000:.2f} 万"
    )
    fraction = event.get("context_fraction")
    context_note = f"，context: {float(fraction) * 100:.0f}%" if fraction is not None else ""
    head = (
        f"仍在执行中（第 {turn} 步，已 {minutes:.1f} 分钟，{usage}{context_note}）"
        if turn
        else f"仍在执行中（已 {minutes:.1f} 分钟，{usage}{context_note}）"
    )
    description = clip(redact_secrets(str(event.get("description") or "")), 80)
    command = clip(redact_secrets(str(event.get("command") or "")).replace("`", "'"), 120)
    thinking = clip(redact_secrets(str(event.get("thinking") or "").replace("\n", " ")), 200)
    output = clip(redact_secrets(str(event.get("output") or "")[-300:]), 300)
    lines = [head, f"- 动作：{phase}"]
    if phase_key == "waiting_model":
        # 说明刚把什么交给了模型、正在等它基于什么做决定
        if thinking:
            lines.append(f"- 思考：{thinking}")
        if command:
            detail = f"- 已回报：`{command}`"
            if description:
                detail += f"（{description}）"
            lines.append(detail)
        if output:
            lines.append(f"- 回报内容：{output}")
        if not command:
            lines.append("- 已提交任务，等待模型给出第一步")
    else:
        if description:
            lines.append(f"- 说明：{description}")
        if thinking:
            lines.append(f"- 思考：{thinking}")
        elif command:
            lines.append(f"- 命令：`{command}`")
        if output:
            lines.append(f"- 最近输出：{output}")
    return "\n".join(lines)[:1500]


class StreamSession:
    """一次任务的流式消息会话：单个 stream id 到期前收口换新，任务时长不再被它限制。"""

    def __init__(self, frame, stream_id: str, opened_at: float, started: float | None = None):
        self.frame = frame
        self.stream_id = stream_id
        self.opened_at = opened_at
        self.started = opened_at if started is None else started
        self.switches = 0
        self.watcher: asyncio.Task | None = None
        # 进度状态挂在会话上，会话之间并发执行时不会串台
        self.progress_task: asyncio.Task | None = None
        self.pending_progress = ""
        self.last_progress_at = 0.0
        # 答案流式状态：首个 answer_delta 到达后，气泡从"思考中"占位切到累积答案，
        # 之后按微批间隔刷新（见 ANSWER_FLUSH_INTERVAL），避免逐 token 全量替换导致闪屏。
        self.answer_buffer = ""
        self.answer_started = False
        self.answer_last_flush_at = 0.0
        self.answer_flush_task: asyncio.Task | None = None


class WeComBridge(IMAdapter):
    """用官方 wecom-aibot-python-sdk 承载连接；这里只做消息路由、并发隔离与流式回复生命周期。"""

    STREAM_REFRESH_INTERVAL = 8
    STREAM_TTL = 510
    PROGRESS_MIN_INTERVAL = 5.0
    # 答案流式微批间隔：企微 stream 每次发全量 content，逐 token 替换会闪屏；
    # 累积 token 按此间隔刷一次（每秒约 2 次），体感连续又不闪，远快于阶段进度的 5s。
    ANSWER_FLUSH_INTERVAL = 0.4
    # SDK 只在「已发出、等回执」阶段有 5s 超时；一旦底层 ws.send 卡住（半开连接、代理不断），
    # 所有后续回复都会排在队尾永远不返回，表现为「进度停更、最终结果永远不来」。
    # 因此每条发送都自己加一层硬超时，超时即视为连接假死并重建。
    SEND_TIMEOUT = 20.0
    SEND_FAILURES_BEFORE_RECOVER = 2
    RECONNECT_TIMEOUT = 30.0

    def __init__(self, cfg: Config, bus: MessageBus | None = None):
        super().__init__(bus or MessageBus())
        self.cfg = cfg
        self.sessions: dict[str, StreamSession] = {}
        self.questions = QuestionBoard()  # ask_user_question 的提问/回答配对
        self.bus.on(TOPIC_AGENT_PROGRESS, self._on_agent_progress)
        self.bus.on(TOPIC_AGENT_RESULT, self._on_agent_result)
        self.sdk = WSClient(
            WSClientOptions(
                bot_id=cfg.wecom_bot_id,
                secret=cfg.wecom_secret,
                reconnect_interval=max(1, cfg.wecom_reconnect_delay) * 1000,
                max_reconnect_attempts=-1,
                heartbeat_interval=max(5, cfg.wecom_heartbeat) * 1000,
                ws_url=cfg.wecom_ws_url,
                logger=sdk_logger(),
            )
        )
        self.token_manager = WeComTokenManager(cfg.wecom_bot_id, cfg.wecom_secret, cfg.state_dir / "wecom_token.json")
        self.seen: deque[str] = deque(maxlen=2000)
        self._send_failures = 0
        self._recover_task: asyncio.Task | None = None
        self._register()

    def _now(self) -> float:
        """单一时钟入口，测试里可替换为可控时钟。"""
        return time.monotonic()

    def _register(self) -> None:
        events: dict[str, Any] = {
            "message.text": self._on_message,
            "message.mixed": self._on_message,
            "message.voice": self._on_message,
            "message.image": self._on_message,
            "message.file": self._on_message,
            "event.enter_chat": self._on_enter,
            "event.disconnected_event": self._on_kicked,
            "connected": self._on_connected,
            "authenticated": self._on_authenticated,
            "disconnected": self._on_disconnected,
            "reconnecting": self._on_reconnecting,
            "error": self._on_error,
        }
        for event, handler in events.items():
            self.sdk.on(event, handler)

    async def run(self) -> None:  # pragma: no cover - 长连接生命周期，依赖真实 SDK 事件循环
        try:
            await self.token_manager.get()
            logger.info("WeCom OpenAPI Token 已就绪（带缓存与过期刷新）")
        except Exception as exc:
            logger.warning(f"WeCom Token 预热失败（不影响长连接）：{exc}")
        logger.info(f"WeCom 长连接启动：{self.cfg.wecom_ws_url}")
        await self.sdk.connect()
        cancelled = False
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
        try:
            self.sdk.disconnect()
        except Exception as exc:
            logger.error(f"WeCom 断开异常：{type(exc).__name__}: {exc}")
        if cancelled:
            raise asyncio.CancelledError()

    async def _wait_connected(self, timeout: float = 60.0) -> bool:  # pragma: no cover - 依赖真实重连时序
        """等待长连接恢复（SDK 自动重连期间），超时返回 False。"""
        deadline = time.monotonic() + timeout
        while True:
            if self.sdk.is_connected:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(1)

    async def _reply(self, frame, content: str, stream_id: str, finish: bool = False, retry: int = 0) -> bool:
        """发送流式回复；断线/假死时等待重连后重试 retry 次（主要用于最终结果）。"""
        text = wecom_truncate(content or "任务已结束，但没有输出。")
        attempts = retry + 1
        for attempt in range(attempts):
            try:
                await self._send_stream(frame, stream_id, text, finish)
                self._send_failures = 0
                return True
            except TimeoutError:  # pragma: no cover - 假死连接重建/重发路径
                logger.warning(f"WeCom 发送超时（{self.SEND_TIMEOUT:.0f}s 内未回执），连接可能已假死")
                await self._recover_connection()
            except Exception as exc:
                logger.error(f"WeCom 回复失败：{type(exc).__name__}: {exc}")
                await self._recover_connection()
            if attempt + 1 >= attempts:
                return False
            if not self.sdk.is_connected:  # pragma: no cover - 断线等待重连
                logger.warning("WeCom 长连接断开，等待自动重连后重发…")
                if not await self._wait_connected(60.0):
                    logger.error("WeCom 长连接 60 秒内未恢复，放弃本次发送")
                    return False
            await asyncio.sleep(2.0)  # pragma: no cover
        return False  # pragma: no cover

    async def _send_stream(self, frame, stream_id: str, content: str, finish: bool) -> None:
        """单次发送加硬超时：SDK 内部队列卡住时不会把调用方一起拖死。"""
        await asyncio.wait_for(
            self.sdk.reply_stream(frame, stream_id, content, finish=finish),
            timeout=self.SEND_TIMEOUT,
        )

    async def send_text(self, text: str, chatid: str = "") -> str:
        """出站 sender（gateway WeComChannel / 出站 dispatcher 的唯一发送入口）。

        目标回退链（issue #30）：显式 chatid > 管理员 userid（wecom.admin_userid，
        经 Config.wecom_admin_userid 加载）> allow_from 白名单唯一项；仍无则显式报错，
        绝不静默不发。
        """
        cfg = self.cfg
        target = chatid or str(getattr(cfg, "wecom_admin_userid", "") or "")
        if not target:
            allow_raw = str(getattr(cfg, "wecom_allow_from", "") or "")
            allow_items = [u.strip() for u in allow_raw.split(",") if u.strip() and u.strip() != "*"]
            # 含 "*"（所有人开放）时语义不明，不作唯一项兜底
            if "*" not in {u.strip() for u in allow_raw.split(",")} and len(allow_items) == 1:
                target = allow_items[0]
        if not target:
            return "错误：缺少企微发送目标（chatid/userid），且未配置 wecom.admin_userid 或唯一 allow_from"
        body = {"msgtype": "markdown", "markdown": {"content": text}}
        ok = await self._send_proactive(target, body)
        return "已发送到企微" if ok else "企微发送失败"

    async def _send_proactive(self, chatid: str, body: dict) -> bool:
        """主动推送消息（aibot_send_msg）：提问与文件发送用，不占用回调回复窗口。"""
        try:
            await asyncio.wait_for(self.sdk.send_message(chatid, body), timeout=self.SEND_TIMEOUT)
            self._send_failures = 0
            return True
        except Exception as exc:
            logger.warning(f"WeCom 主动发送失败：{type(exc).__name__}: {exc}")
            self._note_send_failure()
            return False

    def _frame_send(self):
        """素材上传帧发送器：SDK 1.0.2 无公开 upload_media，走底层连接 send_reply 自实现三步协议。"""
        ws_send = self.sdk._ws_manager.send_reply

        async def send(req_id: str, body: dict, cmd: str):
            return await asyncio.wait_for(ws_send(req_id, body, cmd), timeout=self.SEND_TIMEOUT)

        return send

    async def _upload_media(self, data: bytes, kind: str, filename: str) -> str:
        """上传临时素材并返回 media_id（outbound.upload_media 的桥层入口）。"""
        return await outbound.upload_media(self._frame_send(), data, type=kind, filename=filename)

    async def _recover_connection(self) -> None:
        """连续发送无响应时重建长连接，修掉半开连接导致的永久静默。"""
        task = self._recover_task
        if (
            task is not None and not task.done() and task is not asyncio.current_task()
        ):  # pragma: no cover - 已有重建任务
            return
        self._send_failures += 1
        if self._send_failures < self.SEND_FAILURES_BEFORE_RECOVER:  # pragma: no cover - 未达重建阈值
            return
        self._send_failures = 0
        logger.warning("WeCom 长连接连续发送无响应，判定连接假死，正在重建…")
        try:
            self.sdk.disconnect()
        except Exception as exc:  # pragma: no cover - 断开异常
            logger.error(f"WeCom 断开异常：{type(exc).__name__}: {exc}")
        await asyncio.sleep(1.0)
        try:
            await asyncio.wait_for(self.sdk.connect(), timeout=self.RECONNECT_TIMEOUT)
            logger.info("WeCom 长连接已重建")
        except Exception as exc:  # pragma: no cover - 重建失败
            logger.error(f"WeCom 长连接重建失败：{type(exc).__name__}: {exc}")

    def _note_send_failure(self) -> None:
        """进度发送失败时只安排一次后台重建，避免被进度任务收尾时取消。"""
        task = self._recover_task
        if task is not None and not task.done():  # pragma: no cover - 重建已在进行
            return
        self._recover_task = asyncio.create_task(self._recover_connection())

    async def _close_stream(self, session: StreamSession) -> None:
        """stream id 到期前用一条 finish=True 的短消息收口，避免服务端直接作废。"""
        minutes = max(0.0, self._now() - session.opened_at) / 60
        try:
            await asyncio.wait_for(
                self.sdk.reply_stream(
                    session.frame,
                    session.stream_id,
                    f"…（已执行 {minutes:.0f} 分钟，任务仍在继续，下面换用新的消息继续输出）",
                    finish=True,
                ),
                timeout=10,
            )
        except Exception as exc:  # pragma: no cover - 收口失败继续切换
            logger.warning(f"WeCom stream 收口失败（继续切换）：{type(exc).__name__}: {exc}")

    async def _rotate_if_due(self, session: StreamSession) -> bool:
        """距上次开流超过 STREAM_TTL 时收口旧 id 并换新 id。"""
        if self._now() - session.opened_at < self.STREAM_TTL:
            return False
        await self._close_stream(session)
        session.stream_id = generate_req_id("stream")
        session.opened_at = self._now()
        session.switches += 1
        logger.debug(f"[harness] WeCom stream 已切换第 {session.switches} 次，继续推送进度")
        return True

    def _progress(self, session: StreamSession, text: str, bypass: bool = False) -> None:
        """非阻塞进度刷新：上一条未回执时只留最新文案，回执后立刻补发，不丢更新。

        bypass=True 的关键事件（压缩开始/完成）绕过节流，立即发送，避免被吞。
        """
        session.pending_progress = wecom_truncate(text)
        if bypass:
            session.last_progress_at = 0.0  # 重置节流窗口，保证下一次发送不被 5s 间隔拦截
        task = session.progress_task
        if task is not None and not task.done():
            logger.debug("[harness] WeCom 进度已合并（上一条回执未完成）")
            return
        if (
            not bypass and self._now() - session.last_progress_at < self.PROGRESS_MIN_INTERVAL
        ):  # pragma: no cover - 节流
            return
        self._start_progress_send(session)

    def _start_progress_send(self, session: StreamSession) -> None:
        text, session.pending_progress = session.pending_progress, ""
        if not text:  # pragma: no cover - 空进度防御
            return
        session.last_progress_at = self._now()

        async def _send() -> None:
            try:
                await self._send_stream(session.frame, session.stream_id, text, finish=False)
            except TimeoutError:
                logger.warning(f"WeCom 进度发送超时（{self.SEND_TIMEOUT:.0f}s 内未回执）")
                self._note_send_failure()
                raise

        session.progress_task = asyncio.create_task(_send())
        session.progress_task.add_done_callback(lambda task: self._on_progress_done(task, session))

    def _on_progress_done(self, task: asyncio.Task, session: StreamSession) -> None:
        if task.cancelled():  # pragma: no cover - 取消/异常收尾
            return
        exc = task.exception()
        if exc is not None:
            logger.error(f"WeCom 进度刷新失败：{type(exc).__name__}: {exc}")
        if session.pending_progress:  # pragma: no cover - 补发合并进度
            self._start_progress_send(session)

    async def _watch_session(self, session: StreamSession) -> None:
        """任务执行期间的 stream 保活：到期收口换新 id。"""
        try:
            while True:
                await asyncio.sleep(self.STREAM_REFRESH_INTERVAL)
                await self._rotate_if_due(session)
        except asyncio.CancelledError:  # pragma: no cover - 结果送达后收尾
            raise

    def _on_answer_delta(self, session: StreamSession, delta: str) -> None:
        """答案流式增量：累积 token，按微批间隔刷一次气泡。

        企微 stream 每次发的是全量 content，逐 token 替换会导致客户端持续重绘闪屏。
        因此这里只累积 buffer，由单个定时 flush 任务按 ANSWER_FLUSH_INTERVAL 刷新，
        复用单飞 progress_task pipeline（上一条未回执时回执后补发最新文本），既不闪
        也不乱序。首个 delta 立刻刷一次，让用户尽快看到从"思考中"切到答案。
        """
        if not delta:
            return
        first = not session.answer_started
        session.answer_started = True
        session.answer_buffer += delta
        if first:
            self._flush_answer(session)  # 首块立即显示，从占位切到答案
        elif session.answer_flush_task is None or session.answer_flush_task.done():
            session.answer_flush_task = asyncio.create_task(self._answer_flush_loop(session))

    async def _answer_flush_loop(self, session: StreamSession) -> None:
        """微批节流：等一个间隔后把累积文本刷进气泡；后续 delta 会再起新循环。"""
        try:
            await asyncio.sleep(self.ANSWER_FLUSH_INTERVAL)
        except asyncio.CancelledError:  # pragma: no cover - finish 收尾取消
            return
        if session.answer_buffer and session.answer_started:
            self._flush_answer(session)

    def _flush_answer(self, session: StreamSession) -> None:
        """把当前累积答案刷进气泡（整段 redact 防止 secret 跨 chunk 漏脱敏）。"""
        session.answer_last_flush_at = self._now()
        session.pending_progress = wecom_truncate(redact_secrets(session.answer_buffer))
        task = session.progress_task
        if task is not None and not task.done():
            return  # 上一条在途，回执后由 _on_progress_done 补发最新累积文本
        self._start_progress_send(session)

    async def _on_agent_progress(self, payload) -> None:
        session = self.sessions.get(payload.msgid)
        if session is None:  # pragma: no cover - 会话已结束
            return
        event = payload.event or {}
        if event.get("phase") == "answer_delta":
            self._on_answer_delta(session, str(event.get("delta") or ""))
            return
        # 答案已开始逐块显示后，阶段进度不再覆盖气泡（否则"仍在执行中"会把答案盖掉）
        if session.answer_started:
            return
        self._progress(
            session,
            format_progress(event, session.started),
            bypass=bool(event.get("bypass")),
        )

    async def _on_agent_result(self, payload) -> None:
        session = self.sessions.pop(payload.msgid, None)
        if session is None:  # pragma: no cover - 会话已结束
            return
        if session.watcher is not None:
            session.watcher.cancel()
        await self._drain_progress(session)
        await self._rotate_if_due(session)
        text = redact_secrets(payload.text or "")
        if not await self._reply(session.frame, text, session.stream_id, True, retry=3):
            # 旧 stream 可能已被服务端作废：换一个新 id 再发一次，保证结果至少落在一个气泡里
            session.stream_id = generate_req_id("stream")  # pragma: no cover - 换新 stream 兜底
            if not await self._reply(session.frame, text, session.stream_id, True, retry=1):
                logger.error(
                    "WeCom 最终结果发送失败（换新 stream 后仍未送达），用户可能只看到执行中提示"
                )  # pragma: no cover
        logger.info(f"WeCom 任务完成：msgid={payload.msgid}")

    async def _drain_progress(self, session: StreamSession) -> None:
        """收尾前把在途的进度发送等完，避免 finish=True 之后又冒出 finish=False。"""
        # 取消尚未触发的微批 flush 定时任务，防止 finish 后又有 finish=False 帧冒出
        flush_task = session.answer_flush_task
        if flush_task is not None and not flush_task.done():  # pragma: no cover - 收尾取消
            flush_task.cancel()
        session.answer_flush_task = None
        session.pending_progress = ""
        task = session.progress_task
        if task is not None and not task.done():  # pragma: no cover - 在途进度等待/取消
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                task.cancel()
        session.progress_task = None

    async def _collect_attachments(self, media_items: list[dict], msgid: str) -> list[MediaRef]:
        """下载（含 aeskey 解密）并落盘媒体分片；单条失败/超限只跳过该条。"""
        refs: list[MediaRef] = []
        if not media_items:
            return refs
        media_dir = self.cfg.state_dir / "media"
        for index, item in enumerate(media_items, 1):
            try:
                data, download_name = await self.sdk.download_file(item["url"], item["aes_key"] or None)
            except Exception as exc:
                logger.warning(f"WeCom 媒体下载失败（已跳过）：{item['kind']} {type(exc).__name__}: {exc}")
                continue
            if len(data) > MAX_MEDIA_BYTES:
                logger.warning(f"WeCom 媒体超过 {MAX_MEDIA_BYTES} 字节上限（已跳过）：{item['kind']}")
                continue
            filename = sanitize_filename(item["filename"] or download_name or f"{item['kind']}_{index}")
            mime = guess_mime(filename, item["kind"])
            target = media_dir / f"{msgid or 'msg'}_{index}_{filename}"
            try:
                media_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                media_dir.chmod(0o700)
                target.write_bytes(data)
                target.chmod(0o600)  # 媒体可能含敏感截图
            except OSError as exc:  # pragma: no cover - 落盘失败
                logger.warning(f"WeCom 媒体落盘失败（已跳过）：{type(exc).__name__}: {exc}")
                continue
            refs.append(MediaRef(kind=item["kind"], path=str(target), filename=filename, mime=mime, size=len(data)))
        return refs

    @staticmethod
    def _build_task(chattype: str, chat: str, user: str, text: str, attachments: list[MediaRef]) -> str:
        head = (
            f"以下是企业微信 {chattype} 会话（{chat}）中用户 {user} 发来的任务，"
            f"请执行并把结果作为回复内容：\n\n{text or '（无文字内容，仅有下列附件）'}"
        )
        if not attachments:
            return head
        lines = [f"附件（共 {len(attachments)} 个，已落盘，图片会以视觉内容直接传给你）："]
        for index, ref in enumerate(attachments, 1):
            label = "图片" if ref.kind == "image" else "文件"
            lines.append(f"{index}. [{label}] {ref.path}（{ref.mime}，{ref.size} 字节）")
        return head + "\n" + "\n".join(lines)

    def channel_for(self, msg) -> WeComChannel:
        """为一条入站消息绑定出站能力（Agent 工具经 deps.im 使用）。

        主动发送寻址：单聊用 userid，群聊用 chatid（msg.chat 合成型 "single:xxx" 除外）。
        """
        chat = str(getattr(msg, "chat", "") or "")
        user = str(getattr(msg, "user", "") or "")
        chattype = str(getattr(msg, "chattype", "") or "single")
        return WeComChannel(
            questions=self.questions,
            send_message=self._send_proactive,
            upload=self._upload_media,
            chat=chat,
            user=user,
            chatid=user if chattype == "single" else chat,
        )

    async def _on_message(self, frame) -> None:
        try:
            body = as_dict(frame.get("body"))
            msgid = str(body.get("msgid") or "")
            if msgid and msgid in self.seen:  # pragma: no cover - msgid 去重
                return
            if msgid:
                self.seen.append(msgid)
            text = wecom_text(body)
            media_items = extract_media_items(body)
            attachments = await self._collect_attachments(media_items, msgid)
            session = StreamSession(frame, generate_req_id("stream"), self._now(), started=self._now())
            if not text and not attachments:
                if media_items:
                    await self._reply(
                        frame, "媒体下载失败或超过大小限制，本次未能处理，请改用文字描述。", session.stream_id, True
                    )
                else:
                    await self._reply(frame, "目前只支持文本、图片或文件消息。", session.stream_id, True)
                return
            chattype = str(body.get("chattype") or "single")
            user = str(as_dict(body.get("from")).get("userid") or "unknown")
            chat = str(body.get("chatid") or "") or f"{chattype}:{user}"
            if not wecom_allow_match(self.cfg.wecom_allow_from, user):  # pragma: no cover - 白名单拒绝
                logger.warning(f"WeCom 拒绝未授权用户：user={user}, msgid={msgid}")
                await self._reply(frame, "抱歉，您没有使用该机器人的权限。", session.stream_id, True)
                return
            # 提问的回答：直接投喂等待中的 ask_user_question，不再进任务/steer 调度
            if self.questions.offer(chat, user, format_answer(text, attachments)):
                logger.info(f"WeCom 消息已作为提问回答消费：chat={chat}, user={user}, msgid={msgid}")
                await self._reply(frame, "✓ 已收到回答，正在继续…", session.stream_id, True)
                return
            task = self._build_task(chattype, chat, user, text, attachments)
            if not await self._reply(frame, "收到消息，思考中…", session.stream_id):  # pragma: no cover - 确认发送失败
                return
            key = msgid or generate_req_id("msg")
            self.sessions[key] = session
            session.watcher = asyncio.create_task(self._watch_session(session))
            self.bus.emit(
                TOPIC_IM_MESSAGE,
                InboundMessage(
                    chat=chat, user=user, text=text, task=task, msgid=key, attachments=attachments, chattype=chattype
                ),
            )
        except asyncio.CancelledError:  # pragma: no cover - 取消透传
            raise
        except Exception as exc:  # pragma: no cover - 回调异常兜底
            logger.error(f"WeCom 回调异常：{type(exc).__name__}: {exc}")

    async def _on_enter(self, frame) -> None:  # pragma: no cover - 入会话欢迎语，依赖真实 SDK 事件
        try:
            name = self.cfg.wecom_bot_name or "vxbot"
            await self.sdk.reply_welcome(
                frame,
                {"msgtype": "text", "text": {"content": f"您好！我是{name}，请直接发送任务，我会执行后回复结果。"}},
            )
        except Exception as exc:
            logger.warning(f"WeCom 欢迎语失败：{type(exc).__name__}: {exc}")

    async def _on_kicked(self, frame) -> None:  # pragma: no cover - 被踢事件，依赖真实 SDK 事件
        logger.warning("WeCom 收到 disconnected_event：另一个实例接管了本机器人，本实例停止重连")
        try:
            self.sdk.disconnect()
        except Exception as exc:
            logger.warning(f"WeCom 停止重连失败：{type(exc).__name__}: {exc}")

    async def _on_connected(self) -> None:  # pragma: no cover - 连接状态日志
        logger.info("WeCom WebSocket 已连接")

    async def _on_authenticated(self) -> None:  # pragma: no cover - 连接状态日志
        logger.info("WeCom 订阅认证成功")

    async def _on_disconnected(self, reason: str = "") -> None:  # pragma: no cover - 连接状态日志
        logger.warning(f"WeCom 连接断开：{reason}")

    async def _on_reconnecting(self, attempt: int) -> None:  # pragma: no cover - 连接状态日志
        logger.info(f"WeCom 正在重连（第 {attempt} 次）")

    async def _on_error(self, error: Exception) -> None:  # pragma: no cover - SDK 错误日志
        logger.error(f"WeCom 错误：{type(error).__name__}: {error}")
