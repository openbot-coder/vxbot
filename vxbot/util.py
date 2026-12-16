"""通用工具：日志初始化、截断、脱敏与结构辅助。"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from rich.console import Console

CONSOLE = Console()
ERR_CONSOLE = Console(stderr=True, highlight=False)

LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
_LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s  %(message)s"
_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"

# SDK 等第三方的嘈杂 INFO（下载进度、队列长度等）压到 DEBUG，避免污染默认 INFO 输出
_SDK_INFO_NOISE = re.compile(
    r"(Reply message sent|Reply ack received|queue length|Downloading|downloaded successfully"
    r"|Establishing WebSocket|Disconnecting|File downloaded)",
    re.IGNORECASE,
)


class _SdkLogger:
    """AiBot SDK 的 Logger 适配器：接进标准 logging，默认压掉 DEBUG 级噪音。"""

    def __init__(self, logger: logging.Logger) -> None:
        self._logger = logger

    def debug(self, message: str, *args: object) -> None:
        self._logger.debug(message, *args)

    def info(self, message: str, *args: object) -> None:
        text = str(message)
        level = logging.DEBUG if _SDK_INFO_NOISE.search(text) else logging.INFO
        self._logger.log(level, text, *args)

    def warn(self, message: str, *args: object) -> None:
        self._logger.warning(message, *args)

    def error(self, message: str, *args: object) -> None:
        self._logger.error(message, *args)


def sdk_logger() -> _SdkLogger:
    """给 wecom-aibot SDK 用的 logger，走 vxbot 日志管道。"""
    return _SdkLogger(logging.getLogger("vxbot.sdk"))


def normalize_log_level(value: str | None, default: str = "INFO") -> str:
    level = str(value or default).strip().upper()
    if level == "WARN":
        level = "WARNING"
    if level not in LOG_LEVELS:
        raise SystemExit(f"log_level 必须是 {'/'.join(LOG_LEVELS)} 之一，收到：{value!r}")
    return level


class _RedactFormatter(logging.Formatter):
    """在写入 stderr/文件前统一脱敏（调用方不必逐点 redact）。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


def setup_logging(level: str = "INFO", log_dir: Path | None = None) -> None:
    """配置 vxbot 根 logger：stderr 镜像 + 可选落盘 `.vxbot/logs/`。

    落盘失败不影响主流程；输出统一经 `_RedactFormatter` 脱敏。
    """
    level_name = normalize_log_level(level)
    root = logging.getLogger("vxbot")
    root.setLevel(level_name)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    formatter = _RedactFormatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)
    stream = logging.StreamHandler(sys.stderr)
    stream.setFormatter(formatter)
    root.addHandler(stream)

    if log_dir is not None:
        try:
            log_dir = Path(log_dir)
            log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            log_dir.chmod(0o700)
            file_handler = RotatingFileHandler(
                log_dir / "vxbot.log",
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            (log_dir / "vxbot.log").chmod(0o600)  # 日志可能含命令输出与密钥
            root.addHandler(file_handler)
        except OSError:
            root.warning("日志文件不可写，仅输出到 stderr：log_dir=%s", log_dir)


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def as_list(value) -> list:  # pragma: no cover - 一行防御包装
    return value if isinstance(value, list) else []


def truncate(text: str, limit: int, full_path: Path | None = None) -> str:  # pragma: no cover - 超长截断/落盘 IO
    """中间截断保留头尾；完整输出落盘并在结果中给出路径。"""
    if len(text) <= limit:
        return text
    half = limit // 2
    note = f"…[已截断 {len(text) - limit} 字符"
    if full_path is not None:
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            full_path.write_text(redact_secrets(text), encoding="utf-8")
            full_path.chmod(0o600)
            note += f"；完整输出（已脱敏）：{full_path}"
        except OSError:
            pass
    note += "]…"
    return f"{text[:half]}\n{note}\n{text[-half:]}"


# 覆盖：sk-* / Bearer / 常见 key=value 与 JSON "key": "value" / key: value
# 保留原有的 token|secret|password|api_key 关键字，并补 access_token/refresh_token/authorization/credential
_SECRET_WORD = r"api[_-]?key|secret|password|passwd|token|access[_-]?token|refresh[_-]?token|authorization|credential"
SECRET_RE = re.compile(
    rf"Bearer\s+[A-Za-z0-9._\-/+=]{{8,}}"
    rf"|[\"']?(?:{_SECRET_WORD})[\"']?\s*[:=]\s*(?!bearer\s)[\"']?[^\s,;&\"']+[\"']?"
    rf"|sk-[A-Za-z0-9_-]{{8,}}",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """把常见密钥形态打成 ***；用于工具结果、落盘文件与最终回复。"""
    if not text:
        return text
    return SECRET_RE.sub("***", str(text))


def clip(text: str, limit: int) -> str:
    """压掉换行与多余空白后截断，用于进度消息里的单行摘要。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"
