"""bot-cli：session-search / session-list。"""

from __future__ import annotations

import asyncio

from pydantic_ai.conversation import Conversation
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from vxbot import bot_cli
from vxbot.agent.session import SQLiteConversationStore


def _seed(db_path, conversation_id: str, scope: str, texts: list[str]) -> None:
    store = SQLiteConversationStore(db_path)

    async def main():
        messages = [ModelRequest(parts=[UserPromptPart(content=texts[0])])]
        if len(texts) > 1:
            messages.append(ModelResponse(parts=[TextPart(content=texts[1])]))
        if len(texts) > 2:
            messages.append(ModelRequest(parts=[UserPromptPart(content=texts[2])]))
        await store.save(Conversation(messages=messages, conversation_id=conversation_id), scope=scope)

    asyncio.run(main())
    store.close()


def test_bot_cli_search_and_list(tmp_path, capsys):
    _seed(tmp_path / "sessions.db", "c1", "task:aaaa11112222", ["查询端口 8080", "端口 8080 被 node 占用"])

    args = type(
        "A",
        (),
        {
            "workspace": str(tmp_path),
            "state_dir": str(tmp_path),
            "query": ["端口"],
            "session": None,
            "limit": 10,
        },
    )()
    rc = bot_cli.cmd_session_search(args)
    assert rc == 0
    out = capsys.readouterr().out
    assert "scope=task:aaaa11112222" in out
    assert "conv=c1" in out

    # 限定 session（scope）
    args.session = "task:aaaa11112222"
    rc = bot_cli.cmd_session_search(args)
    assert rc == 0
    assert "conv=c1" in capsys.readouterr().out

    # 限定 session（conversation_id）
    args.session = "c1"
    rc = bot_cli.cmd_session_search(args)
    assert rc == 0
    assert "conv=c1" in capsys.readouterr().out

    # 无命中
    args.query = ["不存在的关键字zzz"]
    args.session = None
    rc = bot_cli.cmd_session_search(args)
    assert rc == 0
    assert "无命中" in capsys.readouterr().out

    rc = bot_cli.cmd_session_list(
        type("A", (), {"workspace": str(tmp_path), "state_dir": str(tmp_path), "limit": 10})()
    )
    assert rc == 0
    assert "conv=c1" in capsys.readouterr().out


def test_bot_cli_short_query_like_fallback(tmp_path, capsys):
    _seed(tmp_path / "sessions.db", "c1", "task:aaaa11112222", ["折线图异常", "已修复"])

    args = type(
        "A",
        (),
        {"workspace": str(tmp_path), "state_dir": str(tmp_path), "query": ["折线"], "session": None, "limit": 10},
    )()
    assert bot_cli.cmd_session_search(args) == 0
    out = capsys.readouterr().out
    assert "conv=c1" in out
