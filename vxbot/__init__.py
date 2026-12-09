"""vxbot：IM 接入 + 消息总线 + Agent 的模块化机器人服务。"""

from __future__ import annotations

__all__ = ["main"]


def main() -> None:
    from .cli import main as _main

    _main()
