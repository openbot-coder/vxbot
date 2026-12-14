"""事件存储：events.db 统一库（facts/state/stream 分层）+ 分级写入。

- events 表：所有总线事件（事实层 im.message/agent.result、状态层 task.*/compact）；
  流式层 agent.progress 不落库（只走内存总线）。
- 与 session.db 的 conversations/entries 表共存于同一 events.db：对话事件同时投影为
  ConversationEntry，避免大模型的对话在两处重复。
- 写入优化事实层同步写（保证不丢）；高频状态事件由异步队列批量 executemany。
- FTS5 trigram 只对事实层建索引，流式层不进索引。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

from ..bus import EventEnvelope
from ..util import redact_secrets

FACT_TOPICS = ("im.message", "agent.result")
STATE_TOPICS = ("task.started", "task.completed", "task.error", "context.compacted")


class EventStore:
    """events.db 事件存储：单连接 WAL + 后台批量 writer。"""

    BATCH_SIZE = 50
    FLUSH_INTERVAL = 0.2  # 秒

    def __init__(self, db_path: Path, *, batch_size: int | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._ensure_schema()
        self.batch_size = batch_size or self.BATCH_SIZE
        self._queue: asyncio.Queue[EventEnvelope] | None = None
        self._writer: asyncio.Task[Any] | None = None

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    ts REAL NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    topic TEXT NOT NULL,
                    target TEXT NOT NULL DEFAULT '',
                    reply_to TEXT NOT NULL DEFAULT '',
                    correlation_id TEXT NOT NULL DEFAULT '',
                    scope TEXT NOT NULL DEFAULT '',
                    layer TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_topic ON events(topic, ts);
                CREATE INDEX IF NOT EXISTS idx_events_corr ON events(correlation_id, ts);
                CREATE INDEX IF NOT EXISTS idx_events_scope ON events(scope, ts);
                CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
                    payload_text, event_id UNINDEXED, tokenize='trigram'
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        if self._writer is not None and not self._writer.done():
            self._writer.cancel()  # pragma: no cover - writer 已结束时无需取消
        with self._lock:
            self._conn.close()

    # -- 写入 -------------------------------------------------------------
    @staticmethod
    def _layer(topic: str) -> str | None:
        if topic in FACT_TOPICS:
            return "fact"
        if topic in STATE_TOPICS:
            return "state"
        return None  # 流式层不落库

    @staticmethod
    def _text(envelope: EventEnvelope) -> str:
        payload = envelope.payload
        if hasattr(payload, "text"):
            return str(payload.text)
        if hasattr(payload, "task"):
            return str(payload.task)
        if isinstance(payload, dict):
            return " ".join(str(v) for v in payload.values() if isinstance(v, (str, int, float)))
        return str(payload)  # pragma: no cover - 其他载荷形态兜底

    def _insert(self, envelopes: list[EventEnvelope]) -> None:
        rows = []
        fts_rows = []
        for e in envelopes:
            layer = self._layer(e.topic)
            if layer is None:
                continue
            text = redact_secrets(self._text(e))
            rows.append(
                (
                    e.event_id,
                    e.ts,
                    e.source,
                    e.topic,
                    e.target,
                    e.reply_to,
                    e.correlation_id,
                    e.scope or getattr(e.payload, "msgid", "") or "",
                    layer,
                    redact_secrets(json.dumps(_jsonable(e.payload), ensure_ascii=False, default=str)),
                )
            )
            if layer == "fact":  # 只有事实层进 FTS
                fts_rows.append((text, e.event_id))
        if not rows:
            return
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.executemany(
                    """INSERT OR IGNORE INTO events
                       (event_id, ts, source, topic, target, reply_to, correlation_id, scope, layer, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
                if fts_rows:
                    self._conn.executemany("INSERT INTO events_fts(payload_text, event_id) VALUES (?, ?)", fts_rows)
                self._conn.commit()
            except BaseException:  # pragma: no cover - 写入异常回滚
                self._conn.rollback()
                raise

    def record(self, envelope: EventEnvelope) -> None:
        """事实层同步写（保证不丢）；状态层入队异步批量写。"""
        if self._layer(envelope.topic) == "fact" or self._queue is None:
            self._insert([envelope])
        else:
            self._queue.put_nowait(envelope)

    async def start(self) -> None:
        self._queue = asyncio.Queue()
        self._writer = asyncio.create_task(self._write_loop())

    async def stop(self) -> None:
        if self._queue is not None:
            await self._queue.join()
        if self._writer is not None:
            self._writer.cancel()  # pragma: no cover - writer 已结束时无需取消
            try:
                await self._writer
            except asyncio.CancelledError:
                pass
            self._writer = None
        self._queue = None

    async def _write_loop(self) -> None:
        assert self._queue is not None
        batch: list[EventEnvelope] = []
        while True:
            try:
                first = await asyncio.wait_for(self._queue.get(), timeout=self.FLUSH_INTERVAL)
            except asyncio.TimeoutError:
                if batch:  # pragma: no cover - 超时后 flush 残留批次
                    self._insert(batch)
                    for _ in batch:
                        self._queue.task_done()
                    batch = []
                continue
            batch.append(first)
            while len(batch) < self.batch_size:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            self._insert(batch)
            for _ in batch:
                self._queue.task_done()
            batch = []

    # -- 查询 -------------------------------------------------------------
    def query(
        self,
        *,
        topic: str | None = None,
        scope: str | None = None,
        correlation_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events WHERE 1=1"
        params: list[Any] = []
        for col, val in (("topic", topic), ("scope", scope), ("correlation_id", correlation_id)):
            if val is not None:
                sql += f" AND {col} = ?"
                params.append(val)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        q = query.strip().replace('"', '""')
        if not q:  # pragma: no cover - 空查询防御
            return []
        with self._lock:
            rows = self._conn.execute(
                """SELECT e.* FROM events_fts f JOIN events e ON e.event_id = f.event_id
                   WHERE events_fts MATCH ? ORDER BY e.seq DESC LIMIT ?""",
                (f'"{q}"', limit),
            ).fetchall()
        return [dict(r) for r in rows]


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):  # pragma: no cover - pydantic 模型载荷
        return value.model_dump(mode="json", default=str)
    if isinstance(value, (str, int, float, bool, list, dict, type(None))):
        return value
    return str(value)
