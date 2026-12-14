"""SQLiteConversationStore 验收：append-only 契约 + FTS 检索。"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.messages import (
    BinaryContent,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.usage import RunUsage

from vxbot.agent.memory.session import SQLiteConversationStore, extract_entry_text


def _conv(conversation_id: str = "c1") -> Conversation:
    return Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="任务")]),
            ModelResponse(parts=[TextPart(content="开始")]),
        ],
        conversation_id=conversation_id,
    )


@pytest.fixture()
def store(tmp_path):
    s = SQLiteConversationStore(tmp_path / "sessions.db")
    yield s
    s.close()


def test_sqlite_appends_incrementally(store):
    """save 只追加新消息，历史不重写。"""

    async def main():
        conv = _conv()
        await store.save(conv)
        conv.messages.append(ModelRequest(parts=[UserPromptPart(content="继续")]))
        await store.save(conv)

        loaded = await store.load("c1")
        assert loaded is not None
        assert [p.content for m in loaded.messages for p in m.parts] == ["任务", "开始", "继续"]

    asyncio.run(main())


def test_sqlite_recovers_after_crash(tmp_path):
    """崩溃恢复：新实例从库读回全量，且能继续追加。"""
    db = tmp_path / "sessions.db"

    async def main():
        store = SQLiteConversationStore(db)
        conv = _conv()
        await store.save(conv)
        store.close()

        restarted = SQLiteConversationStore(db)
        loaded = await restarted.load("c1")
        assert loaded is not None
        assert len(loaded.messages) == 2

        loaded.messages.append(ModelResponse(parts=[TextPart(content="收尾")]))
        await restarted.save(loaded)
        again = await restarted.load("c1")
        assert [p.content for m in again.messages for p in m.parts] == ["任务", "开始", "收尾"]
        restarted.close()

    asyncio.run(main())


def test_sqlite_conflict_on_stale_revision(store):
    """乐观并发：过期 revision 保存被拒。"""

    async def main():
        await store.save(_conv())
        stale = _conv()
        with pytest.raises(ConversationConflict):
            await store.save(stale)

    asyncio.run(main())


def test_sqlite_multimodal_roundtrip(store):
    """BinaryContent 精确读回，且不进全文索引正文。"""

    async def main():
        conv = Conversation(
            messages=[
                ModelRequest(
                    parts=[UserPromptPart(content=["看图", BinaryContent(data=b"\x89PNG", media_type="image/png")])]
                )
            ],
            conversation_id="mm",
        )
        await store.save(conv)
        loaded = await store.load("mm")
        content = loaded.messages[0].parts[0].content
        assert content[0] == "看图"
        assert isinstance(content[1], BinaryContent) and content[1].data == b"\x89PNG"

        text = extract_entry_text(conv.messages[0])
        assert "看图" in text
        assert "iVBOR" not in text and "PNG" not in text.replace("看图", "")

    asyncio.run(main())


def test_sqlite_records_entry_and_delete(store):
    """read_records（scope/limit）、read_entry、delete_record 完整回路。"""

    async def main():
        entries = await store.save(_conv("c1"), scope="task:a")
        await store.save(_conv("c2"), scope="task:b")

        assert [r.conversation_id for r in await store.read_records(scope="task:a")] == ["c1"]
        assert len(await store.read_records(limit=1)) == 1
        assert len(await store.read_records()) == 2

        entry = await store.read_entry(entries[0].id)
        assert entry.id == entries[0].id

        revision = (await store.read_record("c1")).revision
        with pytest.raises(ConversationConflict):
            await store.delete_record("c1", expected_revision="stale")
        await store.delete_record("c1", expected_revision=revision)
        assert await store.read_record("c1") is None
        with pytest.raises(KeyError):
            await store.read_entry(entries[0].id)

    asyncio.run(main())


def test_sqlite_write_record_and_details_conflicts(store):
    """write_record/write_details 冲突分支与 title/metadata 保留语义。"""

    async def main():
        await store.save(_conv("c1"))
        record = await store.read_record("c1")

        with pytest.raises(ConversationConflict):
            await store.write_record(record, expected_revision="stale")
        dangling = replace(record, head_id="missing", revision="r2")
        with pytest.raises(ConversationConflict):
            await store.write_record(dangling, expected_revision=record.revision)

        updated = replace(record, usage=RunUsage(input_tokens=9), revision="r-next")
        await store.write_record(updated, expected_revision=record.revision)
        after = await store.read_record("c1")
        assert after.usage.input_tokens == 9 and after.revision == "r-next" and after.title is None

        revision = (await store.read_record("c1")).revision
        with pytest.raises(ConversationConflict):
            await store.write_details("c1", {"title": "x"}, expected_revision="stale")
        with pytest.raises(ConversationConflict):
            await store.write_details("c1", {"title": "x"}, expected_revision=revision, expected={"title": "不匹配"})
        result = await store.write_details("c1", {"title": "T", "metadata": {"k": 1}}, expected_revision=revision)
        assert result.title == "T" and result.metadata == {"k": 1}

        # write_record 不覆盖 title/metadata
        record2 = await store.read_record("c1")
        await store.write_record(
            replace(record2, usage=RunUsage(input_tokens=10), revision="r3"), expected_revision=record2.revision
        )
        after2 = await store.read_record("c1")
        assert after2.title == "T" and after2.metadata == {"k": 1}

    asyncio.run(main())


def test_sqlite_read_history_chain(store):
    """parent 链按序读回，limit 截断。"""

    async def main():
        conv = _conv("c1")
        await store.save(conv)
        conv.messages.append(ModelRequest(parts=[UserPromptPart(content="第二轮")]))
        await store.save(conv)

        record = await store.read_record("c1")
        history = await store.read_history(record.head_id)
        texts = [
            p.content for e in history for p in e.message.parts if hasattr(p, "content") and isinstance(p.content, str)
        ]
        assert texts == ["任务", "开始", "第二轮"]

        limited = await store.read_history(record.head_id, limit=1)
        assert len(limited) == 1

    asyncio.run(main())


def test_sqlite_search_across_and_scoped(store):
    """跨 session 默认命中；scope / conversation_id 可限定。"""

    async def main():
        await store.save(
            Conversation(
                messages=[
                    ModelRequest(parts=[UserPromptPart(content="查询端口 8080 占用情况")]),
                    ModelResponse(parts=[TextPart(content="端口 8080 被 node 进程占用")]),
                ],
                conversation_id="c1",
            ),
            scope="task:aaaa11112222",
        )
        await store.save(
            Conversation(
                messages=[
                    ModelRequest(parts=[UserPromptPart(content="部署 nginx 到 80 端口")]),
                    ModelResponse(parts=[TextPart(content="nginx 已监听 80")]),
                ],
                conversation_id="c2",
            ),
            scope="task:bbbb33334444",
        )
        await store.save(
            Conversation(
                messages=[
                    ModelRequest(
                        parts=[UserPromptPart(content=["看图", BinaryContent(data=b"x", media_type="image/png")])]
                    ),
                    ModelResponse(parts=[TextPart(content="图里是折线图")]),
                ],
                conversation_id="c3",
            ),
            scope="task:aaaa11112222",
        )

        hits = store.search("端口")
        assert {h["conversation_id"] for h in hits} >= {"c1", "c2"}

        scoped = store.search("端口", scope="task:aaaa11112222")
        assert {h["conversation_id"] for h in scoped} == {"c1"}

        by_conv = store.search("端口", conversation_id="c2")
        assert {h["conversation_id"] for h in by_conv} == {"c2"}

        # 二字短查询走 LIKE，也应命中
        short = store.search("图里")
        assert any(h["conversation_id"] == "c3" for h in short)

        # 命中结构完整
        hit = hits[0]
        assert set(hit) >= {"conversation_id", "scope", "entry_id", "created_at", "role", "snippet"}

    asyncio.run(main())


def test_sqlite_search_skips_binary_garbage(store):
    """base64 二进制不进索引，按图片内容关键字搜不到。"""

    async def main():
        await store.save(
            Conversation(
                messages=[
                    ModelRequest(
                        parts=[
                            UserPromptPart(content=["附件", BinaryContent(data=b"AAAA" * 100, media_type="image/png")])
                        ]
                    )
                ],
                conversation_id="bin",
            )
        )
        assert store.search("AAAA") == []

    asyncio.run(main())


def test_sqlite_tool_return_indexed(store):
    """工具结果正文可被检索。"""

    async def main():
        await store.save(
            Conversation(
                messages=[
                    ModelRequest(parts=[UserPromptPart(content="跑一下")]),
                    ModelResponse(parts=[TextPart(content="执行 bash")]),
                    ModelRequest(
                        parts=[
                            ToolReturnPart(
                                tool_name="bash",
                                content="listening on 0.0.0.0:9229",
                                tool_call_id="t1",
                            )
                        ]
                    ),
                ],
                conversation_id="tool",
            )
        )
        hits = store.search("9229")
        assert hits and hits[0]["role"] == "tool"

    asyncio.run(main())
