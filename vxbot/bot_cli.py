"""bot-cli：bot 管理命令行（与 vxbot 运行时命令分离）。

子命令：
  session-search  跨 session / 限定 session 的全文检索
  session-list    列出最近会话
  wiki-init       初始化 wiki 目录结构
  wiki-ingest     从文件沉淀一条知识到 wiki
  wiki-lint       体检 wiki（孤儿页/断链/过期）
  wiki-graph      重建 wiki 关系图 graph.json
  compaction-stats 查看压缩治理统计（自检跳过/强制裁剪/摘要成败计数）
  events-fix-ts   清理 events.db 中时间语义损坏的行（ts < 1e9，issue #31）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .agent.memory import wiki as wiki_mod
from .agent.memory.session import SQLiteConversationStore
from .config import CONFIG_NAME, read_config_json
from .util import normalize_log_level, setup_logging

USAGE = """bot-cli：vxbot 管理命令行

用法：
  bot-cli session-search <query> [--session ID] [--limit N] [--workspace DIR]
                                     全文检索会话内容（用户消息 / 模型回复 / 工具结果）
                                     --session 同时接受 conversation_id 或 task scope（任务哈希）
  bot-cli session-list [--limit N] [--workspace DIR]
                                     列出最近会话
  bot-cli wiki-init [--workspace DIR] [--state-dir DIR]
                                     初始化 wiki 目录
  bot-cli wiki-ingest <file> [--type lesson] [--workspace DIR] [--state-dir DIR]
                                     从文件沉淀一条知识到 wiki
  bot-cli wiki-lint [--workspace DIR] [--state-dir DIR]
                                     体检 wiki，输出 ERROR/WARN
  bot-cli wiki-graph [--workspace DIR] [--state-dir DIR]
                                     重建 graph.json 并打印统计
  bot-cli compaction-stats [--workspace DIR] [--state-dir DIR]
                                     查看压缩治理统计（issue #13）
  bot-cli events-fix-ts [--apply] [--workspace DIR] [--state-dir DIR]
                                     清理 events.db 中 ts < 1e9 的异常行（issue #31；
                                     默认 dry-run，--apply 先备份再删除）
  bot-cli --help

默认状态目录：<workspace>/.vxbot；库文件 <state_dir>/sessions.db。
config.json 存在时用其 state_dir。"""


def _state_dir(args: argparse.Namespace) -> Path:
    workspace = Path(args.workspace).expanduser().resolve()
    if args.state_dir:
        return Path(args.state_dir).expanduser().resolve()
    # 管理命令只需 state_dir，不要求完整的 provider/wecom 配置
    data = read_config_json(workspace / CONFIG_NAME) or {}
    raw = data.get("state_dir")
    if raw:
        return Path(str(raw)).expanduser().resolve()
    return workspace / ".vxbot"


def _sessions_db(args: argparse.Namespace) -> Path:
    return _state_dir(args) / "sessions.db"


def _print_hit(hit: dict) -> None:
    scope = hit.get("scope") or "-"
    created = hit.get("created_at") or "-"
    role = hit.get("role") or "-"
    snippet = (hit.get("snippet") or "").replace("\n", " ").strip()
    print(f"[{created}] [{role}] scope={scope} conv={hit['conversation_id']} entry={hit['entry_id']}")
    print(f"  {snippet}")


def cmd_session_search(args: argparse.Namespace) -> int:
    query = " ".join(args.query).strip()
    if not query:
        print("请提供检索词：bot-cli session-search <query>")
        return 1
    db = _sessions_db(args)
    if not db.exists():
        print(f"SQLite 会话库不存在：{db}")
        return 1
    store = SQLiteConversationStore(db)
    try:
        session = args.session
        # --session 同时接受 conversation_id 与 scope（channel:chat 或 task_key 12 位哈希）
        hits = store.search(query, scope=session, limit=args.limit)
        if session and not hits:
            hits = store.search(query, conversation_id=session, limit=args.limit)
    finally:
        store.close()

    if not hits:
        print("无命中。")
        return 0
    for hit in hits:
        _print_hit(hit)
    print(f"共 {len(hits)} 条命中（limit={args.limit}）")
    return 0


def cmd_session_list(args: argparse.Namespace) -> int:
    import asyncio

    db = _sessions_db(args)
    if not db.exists():
        print(f"SQLite 会话库不存在：{db}")
        return 1
    store = SQLiteConversationStore(db)
    try:
        records = asyncio.run(store.read_records(limit=args.limit))
    finally:
        store.close()
    if not records:
        print("无会话。")
        return 0
    for record in records:
        title = record.title or "-"
        print(
            f"{record.updated_at.isoformat()}  scope={record.scope or '-'}  "
            f"conv={record.conversation_id}  title={title}  revision={record.revision[:8]}"
        )
    print(f"共 {len(records)} 个会话")
    return 0


def _wiki_bundle_from_args(args: argparse.Namespace) -> Path:
    return wiki_mod.memory_root(_state_dir(args))


def cmd_wiki_init(args: argparse.Namespace) -> int:
    bundle = _wiki_bundle_from_args(args)
    wiki_mod.init_bundle(bundle)
    print(f"wiki 已初始化：{bundle}")
    return 0


def cmd_wiki_ingest(args: argparse.Namespace) -> int:
    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        print(f"文件不存在：{src}")
        return 1
    bundle = _wiki_bundle_from_args(args)
    if not (bundle / "SCHEMA.md").exists():
        wiki_mod.init_bundle(bundle)
    content = src.read_text(encoding="utf-8")
    # 把原始资料落到 raw/，保证 sources[].resource 可追溯且 lint 不报断链
    wiki_mod.atomic_write(bundle / "raw" / src.name, content)
    path, created = wiki_mod.write_page(
        bundle,
        args.type,
        src.stem,
        content,
        description=content.strip().splitlines()[0][:80] if content.strip() else "",
        tags=[args.type],
        source=f"raw/{src.name}",
    )
    print(f"[{'新建' if created else '已存在'}] {path.relative_to(bundle).as_posix()}")
    return 0


def cmd_wiki_lint(args: argparse.Namespace) -> int:
    bundle = _wiki_bundle_from_args(args)
    if not bundle.is_dir():
        print(f"wiki 目录不存在：{bundle}（先跑 wiki-init）")
        return 1
    report = wiki_mod.run_lint(bundle)
    for e in report["errors"]:
        print(f"ERROR {e}")
    for w in report["warns"]:
        print(f"WARN  {w}")
    print(f"lint: {len(report['errors'])} error(s), {len(report['warns'])} warn(s)")
    return 1 if report["errors"] else 0


def cmd_wiki_graph(args: argparse.Namespace) -> int:
    bundle = _wiki_bundle_from_args(args)
    if not bundle.is_dir():
        print(f"wiki 目录不存在：{bundle}（先跑 wiki-init）")
        return 1
    graph = wiki_mod.build_graph(bundle)
    s = graph["stats"]
    print(
        f"graph: {s['concepts']} concepts, {s['assets']} assets, {s['missing']} missing, "
        f"{s['edges']} edges ({s['inferred_edges']} inferred), {s['orphans']} orphans"
    )
    return 0


def cmd_compaction_stats(args: argparse.Namespace) -> int:
    """读取旧版（自研压缩层）遗留的 compaction_stats.json。

    压缩层已迁至 pydantic-ai-harness，官方通过 Pydantic Logfire 事件与
    compact_messages span 上报（compaction.strategy / compaction.reclaim 等）。
    本命令仅用于兼容读取历史统计文件；新统计请查 Logfire。
    """
    import json

    path = _state_dir(args) / "compaction_stats.json"
    try:
        stats = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError):
        stats = {}
    if not stats:
        print("暂无旧版压缩统计（官方压缩统计请查 Logfire 的 compact_messages span）")
        return 0
    for key in sorted(stats):
        print(f"{key}: {stats[key]}")
    return 0


def cmd_events_fix_ts(args: argparse.Namespace) -> int:
    """issue #31：清理 events.db 中时间语义损坏的异常行。

    历史 EventEnvelope 用 loop.time()/0.0 填 ts，落库后这些值（< 1e9，即 2001-09
    之前）既不是 epoch 也无法按真实时间查询。该命令先备份库文件，再删除异常行
    （时间信息已不可恢复，保留只会污染按 ts 排序/查询）。默认 dry-run 只报告。
    """
    import shutil
    import sqlite3
    import time as _time

    db = _state_dir(args) / "events.db"
    if not db.exists():
        print(f"库文件不存在：{db}")
        return 0
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        bad = conn.execute("SELECT COUNT(*) FROM events WHERE ts < 1e9").fetchone()[0]
        if bad == 0:
            print("无异常行（所有 ts >= 1e9），无需处理")
            return 0
        if not args.apply:
            print(f"dry-run：发现 {bad} 行异常 ts（< 1e9），示例：")
            for event_id, ts, topic in conn.execute("SELECT event_id, ts, topic FROM events WHERE ts < 1e9 LIMIT 5"):
                print(f"  event_id={event_id} ts={ts!r} topic={topic}")
            print("执行清理请加 --apply（会先自动备份库文件）")
            return 0
        backup = db.with_name(f"{db.name}.bak-{int(_time.time())}")
        shutil.copy2(db, backup)
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute("DELETE FROM events WHERE ts < 1e9")
        conn.commit()
        print(f"已备份到 {backup}；删除 {cur.rowcount} 行异常数据（ts < 1e9）")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if any(arg in ("-h", "--help") for arg in argv) or not argv:
        print(USAGE)
        return

    command, rest = argv[0], argv[1:]
    common = argparse.ArgumentParser(prog="bot-cli", add_help=True)
    common.add_argument("--workspace", default=".")
    common.add_argument("--state-dir", default=None)
    common.add_argument("--log-level", default=None, help="日志级别 DEBUG/INFO/WARNING/ERROR（默认 INFO）")

    if command == "session-search":
        common.add_argument("query", nargs="*")
        common.add_argument("--session", default=None, help="限定 session：conversation_id 或 task scope")
        common.add_argument("--limit", type=int, default=20)
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_session_search(args))
    if command == "session-list":
        common.add_argument("--limit", type=int, default=20)
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_session_list(args))
    if command == "wiki-init":
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_wiki_init(args))
    if command == "wiki-ingest":
        common.add_argument("file")
        common.add_argument("--type", default="lesson")
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_wiki_ingest(args))
    if command == "wiki-lint":
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_wiki_lint(args))
    if command == "wiki-graph":
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_wiki_graph(args))
    if command == "compaction-stats":
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_compaction_stats(args))
    if command == "events-fix-ts":
        common.add_argument("--apply", action="store_true", help="执行清理（默认 dry-run；先备份再删除）")
        args = common.parse_args(rest)
        setup_logging(normalize_log_level(args.log_level), log_dir=_state_dir(args) / "logs")
        raise SystemExit(cmd_events_fix_ts(args))

    print(USAGE)
    raise SystemExit(2)


if __name__ == "__main__":  # pragma: no cover
    main()
