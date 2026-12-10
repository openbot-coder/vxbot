"""bot-cli：bot 管理命令行（与 vxbot 运行时命令分离）。

子命令：
  session-search  跨 session / 限定 session 的全文检索
  session-list    列出最近会话
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .agent.session import SQLiteConversationStore
from .config import CONFIG_NAME, read_config_json
from .util import normalize_log_level, setup_logging

USAGE = """bot-cli：vxbot 管理命令行

用法：
  bot-cli session-search <query> [--session ID] [--limit N] [--workspace DIR]
                                     全文检索会话内容（用户消息 / 模型回复 / 工具结果）
                                     --session 同时接受 conversation_id 或 task scope（任务哈希）
  bot-cli session-list [--limit N] [--workspace DIR]
                                     列出最近会话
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
        # --session 同时接受 conversation_id 与 scope（task_key 12 位哈希）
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

    print(USAGE)
    raise SystemExit(2)


if __name__ == "__main__":  # pragma: no cover
    main()
