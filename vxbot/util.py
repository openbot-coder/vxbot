"""通用工具：日志、截断、脱敏与结构辅助。"""

from __future__ import annotations

import re
from pathlib import Path

from rich.console import Console

CONSOLE = Console()
ERR_CONSOLE = Console(stderr=True, highlight=False)


def log(message: str) -> None:
    ERR_CONSOLE.print(message, markup=False, highlight=False)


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
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(text, encoding="utf-8")
            note += f"；完整输出：{full_path}"
        except OSError:
            pass
    note += "]…"
    return f"{text[:half]}\n{note}\n{text[-half:]}"


SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{8,})|((?:token|secret|password|api_key)\s*=\s*[^\s&]+)", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    return SECRET_RE.sub("***", text)


def clip(text: str, limit: int) -> str:
    """压掉换行与多余空白后截断，用于进度消息里的单行摘要。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"
