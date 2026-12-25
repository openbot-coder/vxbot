"""基础文件工具：ls / read_file / glob / grep / write_file / str_replace。

纯函数层：路径相对 cfg.workdir 解析，绝对路径照常使用（与 bash 工具一致，
容器内不设额外沙箱）；输出一律经 truncate 截断，避免占用上下文。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from uuid import uuid4

from ...util import truncate


def resolve_path(workdir: Path, path: str) -> Path:
    """相对路径基于工作目录解析，绝对路径原样返回。"""
    p = Path(path).expanduser()
    return p if p.is_absolute() else Path(workdir) / p


def list_dir(path: str, workdir: Path, output_limit: int) -> str:
    """列目录：目录在前、文件在后，各自按名字排序。"""
    d = resolve_path(workdir, path)
    if not d.exists():
        return f"错误：路径不存在：{d}"
    if not d.is_dir():
        return f"错误：不是目录：{d}"
    entries = sorted(d.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    lines = [f"{'d' if p.is_dir() else 'f'}  {p.name}" for p in entries]
    return truncate("\n".join(lines) or "（空目录）", output_limit)


def read_file(path: str, workdir: Path, offset: int = 1, limit: int = 2000, output_limit: int = 8000) -> str:
    """按行读文件，带 1 起始行号；offset/limit 用于分段查看大文件。"""
    f = resolve_path(workdir, path)
    if not f.exists():
        return f"错误：文件不存在：{f}"
    if not f.is_file():
        return f"错误：不是文件：{f}"
    text = f.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max(0, offset - 1)
    selected = lines[start : start + limit]
    numbered = [f"{i + 1}: {line}" for i, line in enumerate(selected, start)]
    header = f"{f} 共 {len(lines)} 行，显示 {start + 1}-{start + len(selected)}"
    return truncate(header + "\n" + "\n".join(numbered), output_limit)


def glob_files(pattern: str, path: str, workdir: Path, output_limit: int) -> str:
    """在目录下按 glob 模式匹配路径（支持 `**`）。"""
    base = resolve_path(workdir, path)
    if not base.is_dir():
        return f"错误：目录不存在：{base}"
    matches = sorted(str(p) for p in base.glob(pattern))
    return truncate("\n".join(matches) or "（无匹配）", output_limit)


def grep_files(
    pattern: str,
    path: str,
    workdir: Path,
    output_limit: int,
    glob_pattern: str = "*",
    max_results: int = 100,
) -> str:
    """按正则搜索文件（文件或目录）；目录用 glob_pattern 筛选文件。"""
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"错误：正则无效：{exc}"
    target = resolve_path(workdir, path)
    if not target.exists():
        return f"错误：路径不存在：{target}"
    files = [target] if target.is_file() else sorted(p for p in target.rglob(glob_pattern) if p.is_file())
    hits: list[str] = []
    for f in files:
        if not f.is_file():  # pragma: no cover - rglob 已过滤文件，目录项防御
            continue
        for no, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if regex.search(line):
                hits.append(f"{f}:{no}: {line}")
                if len(hits) >= max_results:
                    return truncate("\n".join(hits), output_limit)
    return truncate("\n".join(hits) or "（无匹配）", output_limit)


def _atomic_write(path: Path, content: str) -> None:
    """原子写入：同目录临时文件 + os.replace，避免半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():  # 清理残留临时文件；清理失败静默容忍（如无权限目录），避免掩盖真实异常
            try:
                tmp.unlink()
            except OSError:
                pass


def write_file(path: str, content: str, workdir: Path) -> str:
    """写文件（自动创建父目录），返回路径与字符数。"""
    f = resolve_path(workdir, path)
    try:
        _atomic_write(f, content)
    except OSError as e:
        # 写系统路径（/etc 等）无权限时返回可读错误，引导模型改用 shell + sudo，而非异常穿透终止 LLM 调用
        return f"写入失败：{f}（{e.strerror or e}）。如需写系统路径（/etc 等），请改用 shell 工具配合 sudo。"
    return f"已写入 {f}（{len(content)} 字符）"


def str_replace(path: str, old: str, new: str, workdir: Path, replace_all: bool = False) -> str:
    """精确字符串替换；多处命中且未指定 replace_all 时拒绝，避免误改。"""
    f = resolve_path(workdir, path)
    if not f.is_file():
        return f"错误：文件不存在：{f}"
    if not old:
        return "错误：old_string 不能为空"
    try:
        text = f.read_text(encoding="utf-8")
    except OSError as e:
        return f"读取失败：{f}（{e.strerror or e}）。如需读取系统路径文件，请改用 shell 工具配合 sudo。"
    count = text.count(old)
    if count == 0:
        return "错误：未找到要替换的内容"
    if count > 1 and not replace_all:
        return f"错误：找到 {count} 处匹配，请提供更长上下文或设置 replace_all=True"
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    try:
        _atomic_write(f, updated)
    except OSError as e:
        return f"写入失败：{f}（{e.strerror or e}）。如需修改系统路径文件，请改用 shell 工具配合 sudo。"
    return f"已替换 {count if replace_all else 1} 处：{f}"
