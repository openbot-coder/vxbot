"""SQLite 后端与 bot-cli 的边界/入口覆盖：文本抽取、角色、事务回滚、CLI 分发。"""

from __future__ import annotations

import asyncio
import json

import pytest
from pydantic_ai.conversation_store import ConversationEntry, ConversationRecord
from pydantic_ai.messages import (
    BinaryContent,
    CachePoint,
    CompactionPart,
    ImageUrl,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    StructuredContent,
    TextContent,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from vxbot import bot_cli
from vxbot.agent.memory.session import SQLiteConversationStore, extract_entry_text, message_role


def _entry(message) -> ConversationEntry:
    return ConversationEntry(parent_id=None, message=message)


def test_extract_entry_text_edge_cases():
    assert extract_entry_text(ModelRequest(parts=[])) == ""

    # ToolReturnPart content 可为 None
    assert extract_entry_text(ModelRequest(parts=[ToolReturnPart(tool_name="t", content=None, tool_call_id="1")])) == ""

    mixed = UserPromptPart(
        content=[
            "文本",
            TextContent(content="富文本"),
            BinaryContent(data=b"\x00\x01", media_type="image/png"),
            ImageUrl(url="https://example.invalid/a.png"),
        ]
    )
    text = extract_entry_text(ModelRequest(parts=[mixed]))
    assert "文本" in text and "富文本" in text
    assert "example.invalid/a.png" in text
    assert "AAB" not in text

    # 非 list/str 的 content 走 str() 兜底
    assert extract_entry_text(ModelRequest(parts=[UserPromptPart(content=("元组", "两项"))]))
    scalar = ModelRequest(parts=[ToolReturnPart(tool_name="t", content=123, tool_call_id="1")])
    assert "123" in extract_entry_text(scalar)

    # 无 url 但有 content 的 UserContent（StructuredContent 子类）
    structured = UserPromptPart(content=[StructuredContent(value={"k": "结构化文本"})])
    assert extract_entry_text(ModelRequest(parts=[structured]))  # 不炸即可

    # CachePoint 既无 url 也无 content：不贡献文本
    assert extract_entry_text(ModelRequest(parts=[UserPromptPart(content=["有字", CachePoint()])])) == "有字"

    # _content_texts 对鸭子类型对象的兜底分支
    from types import SimpleNamespace

    from vxbot.agent.memory.session import _content_texts

    assert _content_texts(None) == []
    assert _content_texts(123) == ["123"]
    assert _content_texts([SimpleNamespace(content="duck-content")]) == ["duck-content"]
    assert _content_texts([SimpleNamespace(url="https://x.invalid")]) == ["https://x.invalid"]
    assert _content_texts([SimpleNamespace()]) == []

    thinking = ModelResponse(parts=[ThinkingPart(content="推理")])
    assert "推理" in extract_entry_text(thinking)
    compaction = ModelResponse(parts=[CompactionPart(content="摘要")])
    assert "摘要" in extract_entry_text(compaction)
    assert extract_entry_text(ModelResponse(parts=[CompactionPart(content=None)])) == ""

    # args 循环引用时 JSON 序列化失败，退化为 str
    circular: dict = {}
    circular["self"] = circular
    call = ModelResponse(parts=[ToolCallPart(tool_name="bash", args=circular, tool_call_id="c1")])
    assert "bash" in extract_entry_text(call)

    retry = ModelRequest(parts=[RetryPromptPart(content="重试一下", tool_call_id="c1")])
    assert "重试一下" in extract_entry_text(retry)

    ret = ModelRequest(
        parts=[ToolReturnPart(tool_name="bash", content=["行1", TextContent(content="行2")], tool_call_id="c1")]
    )
    text = extract_entry_text(ret)
    assert "行1" in text and "行2" in text


def test_message_role_labels():
    def role(parts, kind="request"):
        msg = ModelRequest(parts=parts) if kind == "request" else ModelResponse(parts=parts)
        return message_role(_entry(msg))

    assert role([UserPromptPart(content="hi")]) == "user"
    assert role([ToolReturnPart(tool_name="t", content="ok", tool_call_id="1")]) == "tool"
    assert role([ToolCallPart(tool_name="t", args={}, tool_call_id="1")]) == "tool-call"
    assert role([TextPart(content="hi")], kind="response") == "assistant"
    assert role([]) == "user"
    assert role([], kind="response") == "assistant"

    mixed = ModelRequest(
        parts=[UserPromptPart(content="u"), ToolReturnPart(tool_name="t", content="c", tool_call_id="1")]
    )
    assert message_role(_entry(mixed)) == "user"

    # 仅有未知 part 时兜底为 other
    only_other = ModelRequest(parts=[CompactionPart(content="x")])
    assert message_role(_entry(only_other)) == "other"

    # retry-prompt 归类为 retry
    assert role([RetryPromptPart(content="r", tool_call_id="1")]) == "retry"


def test_read_history_breaks_on_dangling_parent(tmp_path):
    store = SQLiteConversationStore(tmp_path / "s.db")
    try:
        e1 = ConversationEntry(parent_id=None, message=ModelRequest(parts=[UserPromptPart(content="a")]))
        e2 = ConversationEntry(parent_id=e1.id, message=ModelResponse(parts=[TextPart(content="b")]))
        e3 = ConversationEntry(parent_id="missing-parent", message=ModelResponse(parts=[TextPart(content="c")]))
        rec = ConversationRecord(conversation_id="c1", head_id=e3.id)
        asyncio.run(store.write_record(rec, new_entries=[e1, e2, e3], expected_revision=None))
        assert asyncio.run(store.read_history("missing-parent")) == []
        history = asyncio.run(store.read_history(e3.id))
        assert [e.id for e in history] == [e3.id]
    finally:
        store.close()


def test_search_empty_query_returns_empty(tmp_path):
    store = SQLiteConversationStore(tmp_path / "s.db")
    try:
        assert store.search("") == []
        assert store.search("   ") == []
    finally:
        store.close()


def test_bot_cli_state_dir_from_config(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"state_dir": str(tmp_path / "custom_state")}), encoding="utf-8")
    args = type("A", (), {"workspace": str(tmp_path), "state_dir": None})()
    assert bot_cli._state_dir(args) == (tmp_path / "custom_state").resolve()
    assert bot_cli._sessions_db(args) == (tmp_path / "custom_state" / "sessions.db").resolve()

    (tmp_path / "config.json").unlink()
    args = type("A", (), {"workspace": str(tmp_path), "state_dir": None})()
    assert bot_cli._state_dir(args) == (tmp_path / ".vxbot").resolve()


def test_bot_cli_main_dispatch_and_help(tmp_path, monkeypatch, capsys):
    # 隔离 CWD：bot_cli 对缺失 state_dir 会调 setup_logging，相对路径会在 CWD 下真实建目录（issue #36）
    monkeypatch.chdir(tmp_path)
    missing_dir = str(tmp_path / "definitely" / "missing" / "path")
    bot_cli.main(["--help"])
    assert "session-search" in capsys.readouterr().out

    bot_cli.main([])
    assert "bot-cli" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["nope"])
    assert exc.value.code == 2
    assert "bot-cli" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["migrate", "--state-dir", missing_dir])
    assert exc.value.code == 2
    assert "session-search" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["session-search", "--state-dir", missing_dir])
    assert exc.value.code == 1
    assert "请提供检索词" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["session-search", "q", "--state-dir", missing_dir])
    assert exc.value.code == 1
    assert "不存在" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["session-list", "--state-dir", missing_dir])
    assert exc.value.code == 1
    assert "不存在" in capsys.readouterr().out
    # 验收：缺失路径拒绝语义保持，且不再向 CWD 泄漏目录
    assert not (tmp_path / "E:").exists()


def test_bot_cli_empty_list(tmp_path, capsys):
    store = SQLiteConversationStore(tmp_path / "sessions.db")
    store.close()

    with pytest.raises(SystemExit) as exc:
        bot_cli.main(["session-list", "--state-dir", str(tmp_path)])
    assert exc.value.code == 0
    assert "无会话" in capsys.readouterr().out
