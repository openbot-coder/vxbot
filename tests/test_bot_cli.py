"""bot-cli：session-search / session-list。"""

from __future__ import annotations

import asyncio

from pydantic_ai.conversation import Conversation
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from vxbot import bot_cli
from vxbot.agent.memory.session import SQLiteConversationStore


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


# ── wiki 命令（阶段 1） ───────────────────────────────────────────────────


def _wiki_args(tmp_path, **overrides):
    values = {"workspace": str(tmp_path), "state_dir": str(tmp_path), "log_level": None}
    values.update(overrides)
    return type("A", (), values)()


def test_bot_cli_wiki_commands(tmp_path, capsys):
    args = _wiki_args(tmp_path)
    assert bot_cli.cmd_wiki_init(args) == 0
    assert "wiki 已初始化" in capsys.readouterr().out
    assert (tmp_path / "memory" / "SCHEMA.md").exists()

    # 从文件沉淀；首次会自动 init
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    src = fresh / "我的经验.md"
    src.write_text("第一条经验正文，足够长。", encoding="utf-8")
    ingest_args = _wiki_args(fresh, file=str(src), type="lesson")
    assert bot_cli.cmd_wiki_ingest(ingest_args) == 0
    assert "[新建]" in capsys.readouterr().out
    assert (fresh / "memory" / "lessons" / "我的经验.md").exists()
    assert (fresh / "memory" / "raw" / "我的经验.md").exists()

    assert bot_cli.cmd_wiki_lint(args) == 0
    assert "lint:" in capsys.readouterr().out
    assert bot_cli.cmd_wiki_graph(args) == 0
    assert "graph:" in capsys.readouterr().out

    # 重复 ingest → 已存在
    assert bot_cli.cmd_wiki_ingest(ingest_args) == 0
    assert "已存在" in capsys.readouterr().out


def test_bot_cli_wiki_defensive(tmp_path, capsys):
    empty = tmp_path / "empty"
    empty.mkdir()
    missing_args = _wiki_args(empty, file=str(tmp_path / "nope.md"), type="lesson")
    assert bot_cli.cmd_wiki_ingest(missing_args) == 1
    assert "文件不存在" in capsys.readouterr().out

    noinit_args = _wiki_args(empty)
    assert bot_cli.cmd_wiki_lint(noinit_args) == 1
    assert "先跑 wiki-init" in capsys.readouterr().out
    assert bot_cli.cmd_wiki_graph(noinit_args) == 1
    assert "先跑 wiki-init" in capsys.readouterr().out

    # lint 有 ERROR/WARN 时逐行输出并退出 1
    wiki = empty / "memory"
    wiki_mod = bot_cli.wiki_mod
    wiki_mod.init_bundle(wiki)
    wiki_mod.atomic_write(wiki / "facts" / "fact_bad.md", "无 frontmatter 的坏页")
    rc = bot_cli.cmd_wiki_lint(noinit_args)
    capsys.readouterr()
    assert rc == 1  # 坏页进 errors 后 lint 返回 1

    # ingest 空内容 → description 空分支
    src = tmp_path / "空白.md"
    src.write_text("", encoding="utf-8")
    assert bot_cli.cmd_wiki_ingest(_wiki_args(empty, file=str(src), type="fact")) == 0
    capsys.readouterr()


def test_bot_cli_main_dispatch_wiki(tmp_path, capsys):
    # 四个 wiki 子命令的分派
    for cmd in ("wiki-init", "wiki-lint", "wiki-graph"):
        try:
            bot_cli.main([cmd, "--workspace", str(tmp_path)])
        except SystemExit as exc:
            assert exc.code == 0
    src = tmp_path / "派发.md"
    src.write_text("正文", encoding="utf-8")
    try:
        bot_cli.main(["wiki-ingest", str(src), "--workspace", str(tmp_path)])
    except SystemExit as exc:
        assert exc.code == 0

    # 未知命令
    try:
        bot_cli.main(["bogus"])
    except SystemExit as exc:
        assert exc.code == 2
    assert "bot-cli" in capsys.readouterr().out


def test_bot_cli_compaction_stats(tmp_path, capsys):
    from vxbot.agent.context import stats as compaction_stats

    # 无统计文件
    try:
        bot_cli.main(["compaction-stats", "--workspace", str(tmp_path), "--state-dir", str(tmp_path)])
    except SystemExit as exc:
        assert exc.code == 0
    assert "暂无旧版压缩统计" in capsys.readouterr().out

    compaction_stats.record_stat(tmp_path, "compacted")
    compaction_stats.record_stat(tmp_path, "selfcheck_skip")
    try:
        bot_cli.main(["compaction-stats", "--workspace", str(tmp_path), "--state-dir", str(tmp_path)])
    except SystemExit as exc:
        assert exc.code == 0
    out = capsys.readouterr().out
    assert "compacted: 1" in out
    assert "selfcheck_skip: 1" in out
