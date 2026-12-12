"""v0.5.0 会话层：SQLite session store（ConversationStore/FTS5）+ memory 机制。

- Session：SQLiteConversationStore 落盘 `.vxbot/sessions.db`，append-only + 乐观并发 revision；
  正文抽纯文本进 FTS5（trigram），供 bot-cli session-search。
- Memory：memory.md 由模型用 bash 维护，裁剪触发时注入回上下文。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from pydantic import TypeAdapter
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)
from pydantic_ai.messages import (
    BinaryContent,
    CompactionPart,
    ModelMessage,
    ModelRequest,
    RetryPromptPart,
    TextContent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RunUsage

_ENTRY_ADAPTER = TypeAdapter(ConversationEntry)
_RECORD_ADAPTER = TypeAdapter(ConversationRecord)
_USAGE_ADAPTER = TypeAdapter(RunUsage)

# FTS5 trigram 需要至少 3 个字符才能稳定命中；更短的查询降级为 LIKE
_TRIGRAM_MIN = 3


def task_key(task: str) -> str:
    """任务标识：任务文本 hash 前 12 位，作为会话 scope。"""
    return hashlib.sha256(task.encode("utf-8")).hexdigest()[:12]


async def load_latest(store: ConversationStore, scope: str) -> Conversation | None:
    """按 scope 取最近一次会话（崩溃恢复/同任务续跑）；没有则 None。"""
    records = await store.read_records(scope=scope, limit=1)
    if not records:
        return None
    return await store.load(records[0].conversation_id, scope=scope)


# ---------------------------------------------------------------------------
# Memory：memory.md 由模型用 bash 维护，裁剪触发时注入回上下文
# ---------------------------------------------------------------------------


def memory_path(state_dir: Path, task: str) -> Path:
    return Path(state_dir) / "memory" / f"{task_key(task)}.md"


def read_memory(path: Path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""


def memory_message(path: Path) -> ModelRequest | None:
    """裁剪后注入记忆：把 memory.md 当前内容作为一条 user 消息。

    memory.md 是独立文件，session 裁剪/compaction 不会动它；
    注入只发生在发给模型的视图上，历史存储保持 append-only。
    """
    content = read_memory(path).strip()
    if not content:
        return None
    return ModelRequest(parts=[UserPromptPart(content=f"[memory]\n{content}")])


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _content_texts(content: Any) -> list[str]:
    """从 UserPromptPart / ToolReturnPart 的 content 里抽出可检索纯文本。"""
    if content is None:
        return []
    if isinstance(content, str):
        return [content]
    if isinstance(content, (list, tuple)):
        out: list[str] = []
        for item in content:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, TextContent):
                out.append(item.content)
            elif isinstance(item, BinaryContent):
                continue  # 图片/文件二进制不进全文索引
            else:
                url = getattr(item, "url", None)
                if isinstance(url, str):
                    out.append(url)
                else:
                    text = getattr(item, "content", None)
                    if isinstance(text, str):
                        out.append(text)
        return out
    return [str(content)]


def extract_entry_text(message: ModelMessage) -> str:
    """把一条消息抽成可检索文本（跳过二进制，避免 FTS 被 base64 污染）。"""
    parts: list[str] = []
    for part in getattr(message, "parts", []) or []:
        if isinstance(part, UserPromptPart):
            parts.extend(_content_texts(part.content))
        elif isinstance(part, TextPart):
            parts.append(part.content)
        elif isinstance(part, ThinkingPart):
            parts.append(part.content)
        elif isinstance(part, CompactionPart):
            if part.content:
                parts.append(part.content)
        elif isinstance(part, ToolReturnPart):
            parts.extend(_content_texts(part.content))
        elif isinstance(part, ToolCallPart):
            parts.append(part.tool_name)
            if part.args is not None:
                try:
                    parts.append(json.dumps(part.args, ensure_ascii=False, default=str))
                except (TypeError, ValueError):
                    parts.append(str(part.args))
        elif isinstance(part, RetryPromptPart):
            parts.extend(_content_texts(part.content))
        else:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                parts.append(content)
    return "\n".join(p for p in parts if p)


def message_role(entry: ConversationEntry) -> str:
    """给检索结果用的角色标签：user / tool / assistant / other。"""
    message = entry.message
    kind = getattr(message, "kind", "")
    roles: list[str] = []
    for part in getattr(message, "parts", []) or []:
        part_kind = getattr(part, "part_kind", "") or getattr(part, "kind", "")
        if part_kind == "user-prompt":
            roles.append("user")
        elif part_kind in ("tool-return", "builtin-tool-return"):
            roles.append("tool")
        elif part_kind == "retry-prompt":
            roles.append("retry")
        elif part_kind in ("text", "thinking"):
            roles.append("assistant")
        elif part_kind in ("tool-call", "builtin-tool-call"):
            roles.append("tool-call")
        else:
            roles.append("other")
    if not roles:
        return "assistant" if kind == "response" else "user" if kind == "request" else "other"
    # 混合时优先展示用户消息，其次工具，最后助手
    for preferred in ("user", "tool", "retry", "tool-call", "assistant"):
        if preferred in roles:
            return preferred
    return roles[0]


def _fts_match_query(query: str) -> str:
    escaped = query.replace('"', '""')
    return f'"{escaped}"'


def _like_pattern(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


class SQLiteConversationStore(ConversationStore):
    """SQLite 后端：record 元数据 + entries 日志 + FTS5 正文索引。"""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.db_path.parent.chmod(0o700)  # 会话全文含命令输出与可能的密钥
        except OSError:  # pragma: no cover - 只读文件系统/Windows
            pass
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        try:
            self.db_path.chmod(0o600)
            for suffix in ("-wal", "-shm"):
                side = Path(str(self.db_path) + suffix)
                if side.exists():
                    side.chmod(0o600)  # pragma: no cover - WAL/SHM 未必存在
        except OSError:  # pragma: no cover - 权限受限平台
            pass
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._ensure_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    conversation_id TEXT PRIMARY KEY,
                    scope TEXT,
                    revision TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    title TEXT,
                    record_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_conv_scope_updated
                    ON conversations(scope, updated_at DESC);

                CREATE TABLE IF NOT EXISTS entries (
                    entry_id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    parent_id TEXT,
                    kind TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    entry_json TEXT NOT NULL,
                    entry_text TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_entries_conv
                    ON entries(conversation_id);
                CREATE INDEX IF NOT EXISTS idx_entries_parent
                    ON entries(parent_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(
                    entry_text,
                    entry_id UNINDEXED,
                    conversation_id UNINDEXED,
                    tokenize='trigram'
                );
                """
            )
            self._conn.commit()

    # -- 序列化 -----------------------------------------------------------

    def _record_from_row(self, row: sqlite3.Row) -> ConversationRecord:
        return _RECORD_ADAPTER.validate_json(row["record_json"])

    def _entry_from_row(self, row: sqlite3.Row) -> ConversationEntry:
        return _ENTRY_ADAPTER.validate_json(row["entry_json"])

    # -- ConversationStore 原语 -----------------------------------------

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT record_json FROM conversations WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
        return None if row is None else self._record_from_row(row)

    async def read_records(self, *, scope: str | None = None, limit: int | None = None) -> Sequence[ConversationRecord]:
        sql = "SELECT record_json FROM conversations"
        params: list[Any] = []
        if scope is not None:
            sql += " WHERE scope = ?"
            params.append(scope)
        sql += " ORDER BY updated_at DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._record_from_row(row) for row in rows]

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT record_json FROM conversations WHERE conversation_id = ?",
                    (record.conversation_id,),
                ).fetchone()
                stored = self._record_from_row(row) if row is not None else None
                if (stored.revision if stored is not None else None) != expected_revision:
                    raise ConversationConflict(record.conversation_id)

                new_ids = {entry.id for entry in new_entries}
                if record.head_id is not None and record.head_id not in new_ids:
                    exists = self._conn.execute(
                        "SELECT 1 FROM entries WHERE entry_id = ?",
                        (record.head_id,),
                    ).fetchone()
                    if exists is None:
                        raise ConversationConflict(record.conversation_id)

                created_at = _now_iso()
                for entry in new_entries:
                    text = extract_entry_text(entry.message)
                    entry_json = _ENTRY_ADAPTER.dump_json(entry).decode("utf-8")
                    self._conn.execute(
                        """
                        INSERT INTO entries(entry_id, conversation_id, parent_id, kind, created_at, entry_json, entry_text)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(entry_id) DO UPDATE SET
                            conversation_id = excluded.conversation_id,
                            parent_id = excluded.parent_id,
                            kind = excluded.kind,
                            entry_json = excluded.entry_json,
                            entry_text = excluded.entry_text
                        """,
                        (
                            entry.id,
                            record.conversation_id,
                            entry.parent_id,
                            entry.kind,
                            created_at,
                            entry_json,
                            text,
                        ),
                    )
                    self._conn.execute(
                        "DELETE FROM entries_fts WHERE entry_id = ?",
                        (entry.id,),
                    )
                    self._conn.execute(
                        "INSERT INTO entries_fts(entry_text, entry_id, conversation_id) VALUES (?, ?, ?)",
                        (text, entry.id, record.conversation_id),
                    )

                if stored is not None:
                    record = replace(record, title=stored.title, metadata=stored.metadata)

                record_json = _RECORD_ADAPTER.dump_json(record).decode("utf-8")
                self._conn.execute(
                    """
                    INSERT INTO conversations(conversation_id, scope, revision, updated_at, title, record_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id) DO UPDATE SET
                        scope = excluded.scope,
                        revision = excluded.revision,
                        updated_at = excluded.updated_at,
                        title = excluded.title,
                        record_json = excluded.record_json
                    """,
                    (
                        record.conversation_id,
                        record.scope,
                        record.revision,
                        record.updated_at.isoformat(),
                        record.title,
                        record_json,
                    ),
                )
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        with self._lock:
            row = self._conn.execute(
                "SELECT entry_json FROM entries WHERE entry_id = ?",
                (entry_id,),
            ).fetchone()
        if row is None:
            raise KeyError(entry_id)
        return self._entry_from_row(row)

    async def read_history(self, head_id: str | None, *, limit: int | None = None) -> list[ConversationEntry]:
        chain: list[ConversationEntry] = []
        entry_id = head_id
        with self._lock:
            while entry_id is not None and (limit is None or len(chain) < limit):
                row = self._conn.execute(
                    "SELECT entry_json FROM entries WHERE entry_id = ?",
                    (entry_id,),
                ).fetchone()
                if row is None:
                    break
                entry = self._entry_from_row(row)
                chain.append(entry)
                entry_id = entry.parent_id
        chain.reverse()
        return chain

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT record_json FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                stored = self._record_from_row(row) if row is not None else None
                if stored is None or stored.revision != expected_revision:
                    raise ConversationConflict(conversation_id)
                self._conn.execute("DELETE FROM entries_fts WHERE conversation_id = ?", (conversation_id,))
                self._conn.execute("DELETE FROM entries WHERE conversation_id = ?", (conversation_id,))
                self._conn.execute("DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,))
                self._conn.commit()
            except BaseException:
                self._conn.rollback()
                raise

    async def write_details(self, conversation_id, details, *, expected_revision, expected=None):
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT record_json FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                stored = self._record_from_row(row) if row is not None else None
                if stored is None or stored.revision != expected_revision:
                    raise ConversationConflict(conversation_id)
                if expected and any(getattr(stored, key) != value for key, value in expected.items()):
                    raise ConversationConflict(conversation_id)
                if "title" in details:
                    stored.title = details["title"]
                if "metadata" in details:
                    stored.metadata = dict(details["metadata"])
                record_json = _RECORD_ADAPTER.dump_json(stored).decode("utf-8")
                self._conn.execute(
                    "UPDATE conversations SET title = ?, record_json = ? WHERE conversation_id = ?",
                    (stored.title, record_json, conversation_id),
                )
                self._conn.commit()
                return stored
            except BaseException:
                self._conn.rollback()
                raise

    # -- 检索（供 bot-cli 使用） -------------------------------------------

    def search(
        self,
        query: str,
        *,
        conversation_id: str | None = None,
        scope: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """全文检索 entry 正文。短查询（<3 字）走 LIKE，其余走 FTS5 trigram。"""
        query = query.strip()
        if not query:
            return []
        use_fts = len(query) >= _TRIGRAM_MIN
        params: list[Any]
        if use_fts:
            sql = """
                SELECT e.entry_id, e.conversation_id, e.parent_id, e.kind, e.created_at, e.entry_json,
                       e.entry_text,
                       c.scope AS conv_scope,
                       snippet(entries_fts, 0, '', '', '…', 16) AS snip
                FROM entries_fts
                JOIN entries e ON e.entry_id = entries_fts.entry_id
                LEFT JOIN conversations c ON c.conversation_id = e.conversation_id
                WHERE entries_fts MATCH ?
            """
            params = [_fts_match_query(query)]
        else:
            sql = """
                SELECT e.entry_id, e.conversation_id, e.parent_id, e.kind, e.created_at, e.entry_json,
                       e.entry_text,
                       c.scope AS conv_scope,
                       substr(e.entry_text, max(1, instr(e.entry_text, ?) - 24), 72) AS snip
                FROM entries e
                LEFT JOIN conversations c ON c.conversation_id = e.conversation_id
                WHERE e.entry_text LIKE ? ESCAPE '\\'
            """
            params = [query, _like_pattern(query)]
        if conversation_id is not None:
            sql += " AND e.conversation_id = ?"
            params.append(conversation_id)
        if scope is not None:
            sql += " AND c.scope = ?"
            params.append(scope)
        sql += " ORDER BY e.created_at DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                entry = self._entry_from_row(row)
                results.append(
                    {
                        "conversation_id": row["conversation_id"],
                        "scope": row["conv_scope"],
                        "entry_id": row["entry_id"],
                        "created_at": row["created_at"],
                        "role": message_role(entry),
                        "snippet": (row["snip"] or "")[:200],
                    }
                )
        return results
