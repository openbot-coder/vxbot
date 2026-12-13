"""用户交互工具的公共层：提问与文件发送的参数校验、路径解析与通道缺省处理。

IM 通道（deps.im）由接入层提供（企微桥的 WeComChannel）；没有通道的环境
（CLI --once、纯测试）返回错误文本而不是抛异常，模型可读并自行降级。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import basic_tools

NO_CHANNEL = "错误：当前会话不支持与用户交互（没有 IM 通道）"

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
MAX_SEND_BYTES = 20 * 1024 * 1024  # 企微文件消息上限约 20MB

ASK_TIMEOUT_MIN = 5.0
ASK_TIMEOUT_MAX = 3600.0
ASK_TIMEOUT_DEFAULT = 300.0


@runtime_checkable
class UserChannel(Protocol):
    """出站交互通道：IM 层为一次会话绑定的提问/发文件能力（结构化协议，鸭子类型匹配）。"""

    async def ask(
        self, question: str, options: list[str] | None = None, timeout: float = 300.0
    ) -> str: ...  # pragma: no cover - 协议存根

    async def send_file(self, data: bytes, filename: str, kind: str = "file") -> str: ...  # pragma: no cover - 协议存根


def media_kind(path: Path, kind: str = "auto") -> str:
    """auto 按后缀判断图片，其余按普通文件；显式指定时只认 file/image。"""
    if kind in ("image", "file"):
        return kind
    return "image" if path.suffix.lower() in IMAGE_SUFFIXES else "file"


def clean_filename(name: str, fallback: str) -> str:
    """去掉目录成分，防止把路径当文件名发给用户。"""
    base = Path(str(name or "").replace("\\", "/")).name.strip().replace("\x00", "")
    return base if base not in ("", ".", "..") else fallback


async def ask(
    channel: Any, question: str, options: list[str] | None = None, timeout: float = ASK_TIMEOUT_DEFAULT
) -> str:
    """校验参数后向用户提问并等待回答；无通道/参数非法返回错误文本。"""
    if channel is None:
        return NO_CHANNEL
    text = str(question or "").strip()
    if not text:
        return "错误：question 不能为空"
    clean_options = [str(item).strip() for item in (options or []) if str(item).strip()]
    try:
        wait = float(timeout)
    except (TypeError, ValueError):  # 直接调用（非 pydantic-ai 校验入参）时的兜底
        wait = ASK_TIMEOUT_DEFAULT
    wait = max(ASK_TIMEOUT_MIN, min(wait, ASK_TIMEOUT_MAX))
    return await channel.ask(text, clean_options, wait)


async def send_file(channel: Any, path: str, workdir: Path, kind: str = "auto", filename: str = "") -> str:
    """解析路径、读文件并交给通道发送；无通道/文件非法返回错误文本。"""
    if channel is None:
        return NO_CHANNEL
    target = basic_tools.resolve_path(workdir, path)
    if not target.is_file():
        return f"错误：文件不存在或不是文件：{target}"
    size = target.stat().st_size
    if size > MAX_SEND_BYTES:
        return f"错误：文件超过 20MB 上限（{size} 字节），请拆分后发送或改用网盘链接"
    data = await asyncio.to_thread(target.read_bytes)
    return await channel.send_file(data, clean_filename(filename or target.name, target.name), media_kind(target, kind))
