"""v0.5.0 Phase 1 会话层验收：增量追加、崩溃恢复、memory 跨裁剪存活。"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from pydantic_ai.conversation import Conversation
from pydantic_ai.conversation_store import ConversationConflict
from pydantic_ai.messages import BinaryContent, ModelRequest, ModelResponse, TextPart, UserPromptPart
from pydantic_ai.usage import RunUsage

from vxbot.agent.session import FileConversationStore, memory_message, memory_path, read_memory, task_key


def _conv(conversation_id: str = "c1") -> Conversation:
    return Conversation(
        messages=[
            ModelRequest(parts=[UserPromptPart(content="任务")]),
            ModelResponse(parts=[TextPart(content="开始")]),
        ],
        conversation_id=conversation_id,
    )


def test_session_appends_incrementally(tmp_path):
    """save 只追加新消息：entries.jsonl 逐行增长，历史不重写。"""

    async def main():
        store = FileConversationStore(tmp_path / "sessions")
        conv = _conv()
        await store.save(conv)
        conv.messages.append(ModelRequest(parts=[UserPromptPart(content="继续")]))
        await store.save(conv)  # save 推进 revision/new_message_index，第二次只追加第 3 条

        entries = (tmp_path / "sessions" / "c1" / "entries.jsonl").read_text(encoding="utf-8")
        assert len(entries.strip().splitlines()) == 3
        loaded = await store.load("c1")
        assert loaded is not None
        assert [p.content for m in loaded.messages for p in m.parts] == ["任务", "开始", "继续"]

    asyncio.run(main())


def test_session_recovers_after_crash(tmp_path):
    """崩溃恢复：新实例（重启）从文件读回全量，且能继续追加。"""

    async def main():
        root = tmp_path / "sessions"
        store = FileConversationStore(root)
        conv = _conv()
        await store.save(conv)

        restarted = FileConversationStore(root)  # 模拟进程重启
        loaded = await restarted.load("c1")
        assert loaded is not None
        assert len(loaded.messages) == 2

        loaded.messages.append(ModelResponse(parts=[TextPart(content="收尾")]))
        await restarted.save(loaded)
        again = await restarted.load("c1")
        assert [p.content for m in again.messages for p in m.parts] == ["任务", "开始", "收尾"]

    asyncio.run(main())


def test_session_tolerates_half_written_line(tmp_path):
    """崩溃留下的半行不拖垮会话：坏行跳过，好行继续加载。"""

    async def main():
        root = tmp_path / "sessions"
        store = FileConversationStore(root)
        await store.save(_conv())
        entries = root / "c1" / "entries.jsonl"
        entries.write_text(entries.read_text(encoding="utf-8") + '\n\n{"partial', encoding="utf-8")

        loaded = await FileConversationStore(root).load("c1")
        assert loaded is not None
        assert len(loaded.messages) == 2

    asyncio.run(main())


def test_session_conflict_on_stale_revision(tmp_path):
    """乐观并发：过期 revision 保存被拒，append-only 不被覆盖写破坏。"""

    async def main():
        store = FileConversationStore(tmp_path / "sessions")
        await store.save(_conv())
        stale = _conv()  # revision=None，不是存储里的 revision
        with pytest.raises(ConversationConflict):
            await store.save(stale)

    asyncio.run(main())


def test_memory_survives_trim(tmp_path):
    """memory 是独立文件：裁剪只作用于消息视图，memory 内容照常注入。"""
    path = memory_path(tmp_path, "长任务")
    assert path == tmp_path / "memory" / f"{task_key('长任务')}.md"
    path.parent.mkdir(parents=True)
    path.write_text("关键事实：目标端口 8080", encoding="utf-8")

    messages = [ModelRequest(parts=[UserPromptPart(content=f"第 {i} 轮")]) for i in range(10)]
    trimmed = messages[:2] + messages[-1:]  # 模拟上下文裁剪

    assert len(trimmed) < len(messages)
    assert read_memory(path) == "关键事实：目标端口 8080"  # 裁剪不碰 memory
    injected = memory_message(path)
    assert injected is not None
    assert "[memory]" in injected.parts[0].content
    assert "目标端口 8080" in injected.parts[0].content


def test_memory_absent_or_empty_injects_nothing(tmp_path):
    assert memory_message(memory_path(tmp_path, "无记忆任务")) is None
    path = memory_path(tmp_path, "空记忆任务")
    path.parent.mkdir(parents=True)
    path.write_text("  \n", encoding="utf-8")
    assert memory_message(path) is None


def test_session_roundtrips_multimodal_parts(tmp_path):
    """多模态 content（BinaryContent）经 session store 落盘并精确读回。"""
    conv = Conversation(
        messages=[
            ModelRequest(
                parts=[UserPromptPart(content=["看图", BinaryContent(data=b"\x89PNG", media_type="image/png")])]
            )
        ],
        conversation_id="mm",
    )
    store = FileConversationStore(tmp_path / "sessions")
    asyncio.run(store.save(conv))
    loaded = asyncio.run(store.load("mm"))
    content = loaded.messages[0].parts[0].content
    assert content[0] == "看图"
    assert isinstance(content[1], BinaryContent) and content[1].data == b"\x89PNG"


def test_store_records_entry_and_delete(tmp_path):
    """read_records（scope/limit）、read_entry、delete_record 的完整回路。"""

    async def main():
        store = FileConversationStore(tmp_path / "sessions")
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

    asyncio.run(main())


def test_store_write_record_and_details_conflicts(tmp_path):
    """write_record/write_details 的冲突分支与无新消息更新。"""

    async def main():
        store = FileConversationStore(tmp_path / "sessions")
        await store.save(_conv("c1"))
        record = await store.read_record("c1")

        with pytest.raises(ConversationConflict):
            await store.write_record(record, expected_revision="stale")
        dangling = replace(record, head_id="missing", revision="r2")
        with pytest.raises(ConversationConflict):
            await store.write_record(dangling, expected_revision=record.revision)

        # 无新消息的记录更新（例如 usage 变更）：entries 不增长，title 保留存储侧（更新走 write_details）
        updated = replace(record, usage=RunUsage(input_tokens=9), revision="r-next")
        await store.write_record(updated, expected_revision=record.revision)
        after = await store.read_record("c1")
        assert after.usage.input_tokens == 9 and after.revision == "r-next" and after.title is None
        lines = (tmp_path / "sessions" / "c1" / "entries.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2

        revision = (await store.read_record("c1")).revision
        with pytest.raises(ConversationConflict):
            await store.write_details("c1", {"title": "x"}, expected_revision="stale")
        with pytest.raises(ConversationConflict):
            await store.write_details("c1", {"title": "x"}, expected_revision=revision, expected={"title": "不匹配"})
        result = await store.write_details("c1", {"title": "T", "metadata": {"k": 1}}, expected_revision=revision)
        assert result.title == "T" and result.metadata == {"k": 1}

    asyncio.run(main())
