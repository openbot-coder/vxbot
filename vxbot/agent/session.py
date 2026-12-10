"""v0.5.0 会话层：append-only session store（JSONL 文件后端）+ memory 机制。

方案见 docs/v0.5.0-upgrade-plan.md §2：
- Session：ConversationStore 子类接文件后端，entries.jsonl 只追加；
  裁剪/compaction 只改模型视图，存储不丢消息（官方 save() 语义）。
- Memory：memory.md 由模型用 bash 维护，裁剪触发时注入回上下文。
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Sequence

from pydantic import TypeAdapter
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import (
    ConversationConflict,
    ConversationEntry,
    ConversationRecord,
    ConversationStore,
)
from pydantic_ai.messages import ModelRequest, UserPromptPart

from ..util import log

_ENTRY_ADAPTER = TypeAdapter(ConversationEntry)
_RECORD_ADAPTER = TypeAdapter(ConversationRecord)


def task_key(task: str) -> str:
    """任务标识：与 v0.4 transcript 同规则（任务文本 hash 前 12 位）。"""
    return hashlib.sha256(task.encode("utf-8")).hexdigest()[:12]


class FileConversationStore(ConversationStore):
    """文件后端：每会话一个目录，entries.jsonl 只追加，record.json 存元数据。

    append-only 语义在 write_record 落实：entries 只按行追加、从不改写；
    record（head_id/revision/usage 等）整体原子替换。跨实例可见 = 崩溃恢复。
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _conv_dir(self, conversation_id: str) -> Path:
        return self.root / conversation_id

    def _entries_path(self, conversation_id: str) -> Path:
        return self._conv_dir(conversation_id) / "entries.jsonl"

    def _record_path(self, conversation_id: str) -> Path:
        return self._conv_dir(conversation_id) / "record.json"

    def _load_entries(self, conversation_id: str) -> dict[str, ConversationEntry]:
        path = self._entries_path(conversation_id)
        entries: dict[str, ConversationEntry] = {}
        if not path.exists():
            return entries
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                entry = _ENTRY_ADAPTER.validate_json(line)
            except Exception:  # 崩溃留下的半行/坏行：跳过，不拖垮整个会话
                log(f"[session] 跳过无法解析的会话条目（{path.name}）")
                continue
            entries[entry.id] = entry
        return entries

    def _all_entries(self) -> dict[str, ConversationEntry]:
        entries: dict[str, ConversationEntry] = {}
        for path in sorted(self.root.glob("*/entries.jsonl")):
            entries.update(self._load_entries(path.parent.name))
        return entries

    def _append_entries(self, conversation_id: str, new_entries: Sequence[ConversationEntry]) -> None:
        if not new_entries:
            return
        path = self._entries_path(conversation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            for entry in new_entries:
                fh.write(_ENTRY_ADAPTER.dump_json(entry).decode("utf-8") + "\n")
            fh.flush()

    def _write_record(self, record: ConversationRecord) -> None:
        path = self._record_path(record.conversation_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(_RECORD_ADAPTER.dump_json(record).decode("utf-8"), encoding="utf-8")
        tmp.replace(path)

    async def read_record(self, conversation_id: str) -> ConversationRecord | None:
        path = self._record_path(conversation_id)
        if not path.exists():
            return None
        return _RECORD_ADAPTER.validate_json(path.read_text(encoding="utf-8"))

    async def read_records(self, *, scope: str | None = None, limit: int | None = None) -> Sequence[ConversationRecord]:
        records = []
        for path in sorted(self.root.glob("*/record.json")):
            record = _RECORD_ADAPTER.validate_json(path.read_text(encoding="utf-8"))
            if scope is None or record.scope == scope:
                records.append(record)
        records.sort(key=lambda r: r.updated_at, reverse=True)
        return records[:limit] if limit is not None else records

    async def write_record(
        self,
        record: ConversationRecord,
        *,
        new_entries: Sequence[ConversationEntry] = (),
        expected_revision: str | None,
    ) -> None:
        stored = await self.read_record(record.conversation_id)
        if (stored.revision if stored is not None else None) != expected_revision:
            raise ConversationConflict(record.conversation_id)
        entries = self._load_entries(record.conversation_id)
        new_ids = {entry.id for entry in new_entries}
        if record.head_id is not None and record.head_id not in entries and record.head_id not in new_ids:
            raise ConversationConflict(record.conversation_id)
        self._append_entries(record.conversation_id, new_entries)
        if stored is not None:
            record = replace(record, title=stored.title, metadata=stored.metadata)
        self._write_record(record)

    async def read_entry(self, entry_id: str) -> ConversationEntry:
        entries = self._all_entries()
        return entries[entry_id]

    async def read_history(self, head_id: str | None, *, limit: int | None = None) -> list[ConversationEntry]:
        # 文件后端一次读全量比按 parent_id 逐条查快，覆写基类的逐条实现
        entries = self._all_entries()
        chain: list[ConversationEntry] = []
        entry_id = head_id
        while entry_id is not None and (limit is None or len(chain) < limit):
            entry = entries[entry_id]
            chain.append(entry)
            entry_id = entry.parent_id
        chain.reverse()
        return chain

    async def delete_record(self, conversation_id: str, *, expected_revision: str) -> None:
        stored = await self.read_record(conversation_id)
        if stored is None or stored.revision != expected_revision:
            raise ConversationConflict(conversation_id)
        for path in (self._entries_path(conversation_id), self._record_path(conversation_id)):
            path.unlink(missing_ok=True)
        self._conv_dir(conversation_id).rmdir()

    async def write_details(self, conversation_id, details, *, expected_revision, expected=None):
        stored = await self.read_record(conversation_id)
        if stored is None or stored.revision != expected_revision:
            raise ConversationConflict(conversation_id)
        if expected and any(getattr(stored, key) != value for key, value in expected.items()):
            raise ConversationConflict(conversation_id)
        if "title" in details:
            stored.title = details["title"]
        if "metadata" in details:
            stored.metadata = dict(details["metadata"])
        self._write_record(stored)
        return stored


# ---------------------------------------------------------------------------
# Memory：memory.md 由模型用 bash 维护，裁剪触发时注入回上下文
# ---------------------------------------------------------------------------


def memory_path(state_dir: Path, task: str) -> Path:
    return Path(state_dir) / "memory" / f"{task_key(task)}.md"


async def load_latest(store: FileConversationStore, scope: str) -> Conversation | None:
    """按 scope 取最近一次会话（崩溃恢复/同任务续跑）；没有则 None。"""
    records = await store.read_records(scope=scope, limit=1)
    if not records:
        return None
    return await store.load(records[0].conversation_id, scope=scope)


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
