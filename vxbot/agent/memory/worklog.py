"""WorkLog：按 scope 保存压缩前的完整工具结果，提供检索与分页回读。

- 存储：`<state_dir>/worklog/<安全 scope>.jsonl`，append-only，每行一条记录；
- 写入前脱敏（复用 util.redact_secrets），目录 0700 / 文件 0600；
- 检索按关键词（大小写不敏感），回读按 offset/limit 分页；
- 无新依赖、无 SQLite schema 变更（不碰 sessions.db 的并发锁）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from ...util import redact_secrets

_SAFE_SCOPE_RE = re.compile(r"[^A-Za-z0-9_:\-]")
MAX_RECORD_CHARS = 200_000  # 单条记录上限，防止异常输出撑爆磁盘


def worklog_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "worklog"


def _path(state_dir: Path, scope: str) -> Path:
    safe = _SAFE_SCOPE_RE.sub("_", str(scope or "default"))[:120] or "default"
    return worklog_dir(state_dir) / f"{safe}.jsonl"


def append_result(state_dir: Path, scope: str, tool_name: str, content: str) -> dict[str, Any]:
    """写入一条完整工具结果，返回含 id 的元数据；失败时返回错误元数据而不抛出。"""
    path = _path(state_dir, scope)
    record = {
        "id": f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}",
        "scope": str(scope or ""),
        "tool": str(tool_name or ""),
        "ts": time.time(),
        "content": redact_secrets(content)[:MAX_RECORD_CHARS],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        path.chmod(0o600)
    except OSError:  # pragma: no cover - 落盘失败不影响主流程
        return {"id": record["id"], "error": "worklog 写入失败"}
    return {k: record[k] for k in ("id", "scope", "tool", "ts")}


def _read_records(state_dir: Path, scope: str) -> list[dict[str, Any]]:
    path = _path(state_dir, scope)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:  # pragma: no cover - 损坏行跳过
            continue
    return out


def search_work_log(state_dir: Path, scope: str, query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """按关键词检索 WorkLog，返回命中记录的 id / tool / 摘要。"""
    records = _read_records(state_dir, scope)
    if not query.strip():
        return []
    q = query.lower()
    hits = []
    for r in reversed(records):
        content = str(r.get("content") or "")
        pos = content.lower().find(q)
        if pos < 0:
            continue
        snippet = content[max(0, pos - 60) : pos + 140]
        hits.append({"id": r.get("id"), "tool": r.get("tool"), "snippet": " ".join(snippet.split())})
        if len(hits) >= top_k:
            break
    return hits


def read_work_log(state_dir: Path, scope: str, record_id: str, offset: int = 0, limit: int = 2000) -> str | None:
    """按 id 分页回读一条完整记录（已脱敏）。"""
    for r in _read_records(state_dir, scope):
        if str(r.get("id")) == str(record_id):
            content = str(r.get("content") or "")
            lines = content.splitlines()
            start = max(0, offset - 1) if offset > 0 else 0
            selected = lines[start : start + limit]
            header = f"[worklog {record_id} {r.get('tool', '')} 共 {len(lines)} 行，显示 {start + 1}-{start + len(selected)}]"
            return header + "\n" + "\n".join(selected)
    return None
