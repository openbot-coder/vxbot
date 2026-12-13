"""企微出站能力：临时素材分片上传 + 提问/文件主动发送（Agent 工具经 deps.im 使用）。

SDK 1.0.2 没有 upload_media（上游 1.0.8 起才有），这里按官方长连接协议自实现三步分片上传：
init → chunk × N → finish 走 WebSocket 帧（aibot_upload_media_*），单片 ≤512KB、≤100 片。
帧发送通过注入的 send_reply(req_id, body, cmd)（即 SDK 连接的 send_reply），便于单测打桩。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import math
from typing import Any, Awaitable, Callable

from aibot import generate_req_id

from ..base import QuestionBoard

CMD_UPLOAD_INIT = "aibot_upload_media_init"
CMD_UPLOAD_CHUNK = "aibot_upload_media_chunk"
CMD_UPLOAD_FINISH = "aibot_upload_media_finish"

UPLOAD_CHUNK_SIZE = 512 * 1024  # 单片 512KB（Base64 编码前）
UPLOAD_MAX_CHUNKS = 100
CHUNK_RETRIES = 2
# 企微文件消息上限约 20MB（与入站 MAX_MEDIA_BYTES 对齐），超过引导用户拆分或走网盘
MAX_FILE_BYTES = 20 * 1024 * 1024

sleep = asyncio.sleep  # 模块级别名：测试把重试等待压成 0

FrameSend = Callable[[str, dict[str, Any], str], Awaitable[Any]]
MessageSend = Callable[[str, dict[str, Any]], Awaitable[bool]]
MediaUpload = Callable[[bytes, str, str], Awaitable[str]]


async def upload_media(send_reply: FrameSend, data: bytes, *, type: str, filename: str) -> str:
    """三步分片上传临时素材，返回 media_id；任一步失败抛 RuntimeError/ValueError。"""
    total = len(data)
    total_chunks = max(1, math.ceil(total / UPLOAD_CHUNK_SIZE))
    if total_chunks > UPLOAD_MAX_CHUNKS:
        raise ValueError(f"文件过大：{total_chunks} 片超过上限 {UPLOAD_MAX_CHUNKS} 片（约 50MB）")
    md5 = hashlib.md5(data).hexdigest()

    init = await send_reply(
        generate_req_id(CMD_UPLOAD_INIT),
        {
            "type": type,
            "filename": filename,
            "total_size": total,
            "total_chunks": total_chunks,
            "md5": md5,
        },
        CMD_UPLOAD_INIT,
    )
    upload_id = str((init.get("body") or {}).get("upload_id") or "")
    if not upload_id:
        raise RuntimeError(f"上传初始化失败，未返回 upload_id：{init}")

    for index in range(total_chunks):
        chunk = data[index * UPLOAD_CHUNK_SIZE : (index + 1) * UPLOAD_CHUNK_SIZE]
        payload = {
            "upload_id": upload_id,
            "chunk_index": index,
            "base64_data": base64.b64encode(chunk).decode("ascii"),
        }
        for attempt in range(CHUNK_RETRIES + 1):
            try:
                await send_reply(generate_req_id(CMD_UPLOAD_CHUNK), payload, CMD_UPLOAD_CHUNK)
                break
            except Exception as exc:
                if attempt >= CHUNK_RETRIES:
                    raise RuntimeError(f"分片 {index} 上传失败（重试 {CHUNK_RETRIES} 次后放弃）：{exc}") from exc
                await sleep(0.5 * (attempt + 1))

    finish = await send_reply(generate_req_id(CMD_UPLOAD_FINISH), {"upload_id": upload_id}, CMD_UPLOAD_FINISH)
    media_id = str((finish.get("body") or {}).get("media_id") or "")
    if not media_id:
        raise RuntimeError(f"上传收尾失败，未返回 media_id：{finish}")
    return media_id


def format_question(question: str, options: list[str] | None) -> str:
    """把问题渲染成 markdown 正文；有选项时列编号清单提示回复序号。"""
    text = str(question or "").strip()
    if not options:
        return text
    lines = [text, ""]
    for index, option in enumerate(options, 1):
        lines.append(f"{index}. {option}")
    lines += ["", "（回复序号或文字回答）"]
    return "\n".join(lines)


class WeComChannel:
    """绑定到一次会话的出站能力：向用户提问（阻塞等待回答）与发送文件。

    与具体会话的关联在构造时给定（chat/user/chatid）；发送与上传以可注入的协程实现，
    传输层细节（硬超时、假死重建）由桥层负责，本类只做业务编排与错误文案。
    """

    def __init__(
        self,
        *,
        questions: QuestionBoard,
        send_message: MessageSend,
        upload: MediaUpload,
        chat: str,
        user: str,
        chatid: str,
    ):
        self.questions = questions
        self._send_message = send_message
        self._upload = upload
        self.chat = chat
        self.user = user
        self.chatid = chatid

    async def ask(self, question: str, options: list[str] | None = None, timeout: float = 300.0) -> str:
        """发问题给用户并等待回答；超时返回超时说明，迟到的回答落回正常调度。"""
        future = self.questions.open(self.chat, self.user)
        try:
            body = {"msgtype": "markdown", "markdown": {"content": format_question(question, options)}}
            if not await self._send_message(self.chatid, body):
                return "错误：问题发送失败（长连接不可用），未能向用户提问"
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError:
                return f"（等待用户回答超时：{timeout:.0f} 秒内未收到回复）"
        finally:
            self.questions.close(self.chat, self.user, future)

    async def send_file(self, data: bytes, filename: str, kind: str = "file") -> str:
        """上传临时素材并主动发 file/image 消息给当前会话。"""
        kind = kind if kind in ("image", "file") else "file"
        if not data:
            return "错误：文件内容为空"
        if len(data) > MAX_FILE_BYTES:
            return f"错误：文件超过 20MB 上限（{len(data)} 字节），请拆分后发送或改用网盘链接"
        try:
            media_id = await self._upload(data, kind, filename)
        except Exception as exc:
            return f"错误：素材上传失败：{type(exc).__name__}: {exc}"
        if not await self._send_message(self.chatid, {"msgtype": kind, kind: {"media_id": media_id}}):
            return "错误：文件消息发送失败（长连接不可用）"
        return f"已发送 {filename}（{len(data)} 字节）"
