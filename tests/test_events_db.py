"""events.db 验收：分级写入、FTS 检索、脱敏、scope/correlation 查询。"""

from __future__ import annotations

import asyncio

from vxbot.agent.events import EventStore
from vxbot.bus import EventEnvelope


def test_fact_sync_write_and_query(tmp_path):
    store = EventStore(tmp_path / "events.db")
    try:
        e = EventEnvelope(
            topic="im.message", payload=type("P", (), {"msgid": "m1", "task": "任务A"})(), scope="bot:chat1"
        )
        store.record(e)
        rows = store.query(topic="im.message")
        assert len(rows) == 1 and rows[0]["scope"] == "bot:chat1"
        assert rows[0]["layer"] == "fact"
    finally:
        store.close()


def test_stream_not_persisted(tmp_path):
    store = EventStore(tmp_path / "events.db")
    try:
        store.record(EventEnvelope(topic="agent.progress", payload={"phase": "tool_done"}))
        assert store.query() == []
    finally:
        store.close()


def test_state_batched_write(tmp_path):
    async def scenario():
        store = EventStore(tmp_path / "events.db", batch_size=2)
        await store.start()
        for i in range(5):
            store.record(EventEnvelope(topic="task.completed", payload={"text": f"完成{i}"}, correlation_id=f"c{i}"))
        await store.stop()
        rows = store.query(topic="task.completed", limit=10)
        assert len(rows) == 5
        assert all(r["layer"] == "state" for r in rows)
        store.close()

    asyncio.run(scenario())


def test_fts_search_only_facts(tmp_path):
    store = EventStore(tmp_path / "events.db")
    try:
        store.record(
            EventEnvelope(topic="im.message", payload=type("P", (), {"msgid": "m", "text": "上海天气怎么样"})())
        )
        store.record(EventEnvelope(topic="task.completed", payload={"text": "上海完成的中间状态"}))
        hits = store.search("上海天气")
        assert len(hits) == 1 and hits[0]["topic"] == "im.message"
    finally:
        store.close()


def test_redaction_in_payload(tmp_path):
    store = EventStore(tmp_path / "events.db")
    try:
        store.record(EventEnvelope(topic="im.message", payload={"msgid": "m", "text": "key sk-abcdefgh12345678"}))
        row = store.query()[0]
        assert "sk-abcdefgh12345678" not in row["payload_json"]
    finally:
        store.close()


def test_query_filters(tmp_path):
    store = EventStore(tmp_path / "events.db")
    try:
        for scope in ("a", "b"):
            store.record(
                EventEnvelope(
                    topic="im.message", payload={"msgid": "m", "text": "x"}, scope=scope, correlation_id=scope
                )
            )
        assert len(store.query(scope="a")) == 1
        assert len(store.query(correlation_id="b")) == 1
    finally:
        store.close()
