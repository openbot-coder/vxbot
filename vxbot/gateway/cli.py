"""Gateway CLI（issue #53 验收④⑥⑦）：状态查看与 token 管理。

- `vxbot gateway status`：聚合内核/心跳/token 元数据（绝不含 token 明文或摘要）；
- `vxbot gateway token add|list|revoke`：token 签发/列表/吊销，落盘仅 SHA-256 摘要。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ..bus import MessageBus
from ..config import Config
from .bootstrap import build_gateway_runtime
from .tokens import TokenRegistry


def _token_path(cfg: Config) -> Path:
    options = getattr(cfg, "gateway", None) or {}
    return Path(cfg.state_dir) / str(options.get("token_file", "gateway_tokens.json"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vxbot gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="查看 gateway 内核/心跳/token 状态")
    tokens = sub.add_parser("token", help="管理出口 token（仅存摘要）")
    tsub = tokens.add_subparsers(dest="action", required=True)
    add = tsub.add_parser("add", help="签发 token（明文仅输出一次）")
    add.add_argument("name")
    add.add_argument("--targets", default="", help="逗号分隔的目标白名单")
    add.add_argument("--ops", default="", help="逗号分隔的 topic/op 白名单")
    add.add_argument("--ttl", type=float, default=None, help="有效期（秒）")
    tsub.add_parser("list", help="列出 token 元数据（不含明文/摘要）")
    revoke = tsub.add_parser("revoke", help="吊销 token")
    revoke.add_argument("name")
    return parser


def cmd_gateway(argv: list[str], *, cfg: Config) -> int:
    """执行 gateway 子命令，返回退出码。"""
    args = _build_parser().parse_args(argv)
    if args.command == "status":
        runtime = build_gateway_runtime(cfg, MessageBus())
        if runtime is None:
            print(json.dumps({"enabled": False}, ensure_ascii=False))
            return 0
        print(json.dumps({"enabled": True, **runtime.status()}, ensure_ascii=False, default=str))
        return 0
    registry = TokenRegistry(_token_path(cfg))
    if args.action == "add":
        targets = tuple(t.strip() for t in str(args.targets).split(",") if t.strip())
        ops = tuple(o.strip() for o in str(args.ops).split(",") if o.strip())
        raw = registry.add(args.name, allowed_targets=targets, allowed_ops=ops, ttl=args.ttl)
        print(json.dumps({"name": args.name, "token": raw}, ensure_ascii=False))
        print("请立即保存明文 token（仅此一次显示），并配置到环境变量 VXBOT_GATEWAY_TOKEN；文件仅存 SHA-256 摘要。")
        return 0
    if args.action == "list":
        print(json.dumps(registry.list_entries(), ensure_ascii=False, default=str))
        return 0
    print(json.dumps({"name": args.name, "revoked": registry.revoke(args.name)}, ensure_ascii=False))
    return 0
