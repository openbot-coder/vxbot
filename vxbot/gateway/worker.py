"""P3 独立进程插件运行器：任一 GatewayPlugin 可拆独立进程，经 NATS 与主内核互操作。

用法：
    python -m vxbot.gateway.worker --config config.json --plugin <name|Class>

安全边界不降级：worker 内复用 GatewayKernel 的 register/dispatch（出口白名单 +
token scope 强校验 + 审计落事件），只注册目标单个插件，不加载内核其余插件。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from vxbot.bus.backends.nats import NATSBackend
from vxbot.bus.core import MessageBus

from .kernel import GatewayKernel
from .tokens import TokenRegistry


class GatewayWorker:
    """单插件独立进程宿主；与主内核共享 NATS subject 和 token 注册表。"""

    def __init__(
        self,
        config: dict[str, Any],
        plugin_name: str,
        *,
        client: Any | None = None,
        backend: Any | None = None,
    ) -> None:
        gw = config.get("gateway") or {}
        entries = list(gw.get("plugins") or [])
        entry = next(
            (
                p
                for p in entries
                if p.get("name") == plugin_name
                or str(p.get("spec", "")).rsplit(":", 1)[-1] == plugin_name
            ),
            None,
        )
        if entry is None:
            raise ValueError(f"独立 worker 未找到插件配置：{plugin_name}")
        self.plugin_name = str(entry.get("name") or plugin_name)
        self.backend = backend or NATSBackend(
            str(gw.get("nats_url", "nats://127.0.0.1:4222")), client=client
        )
        self.bus = MessageBus(self.backend)
        registry = TokenRegistry(
            Path(str(config.get("state_dir", "."))) / str(gw.get("token_file", "gateway_tokens.json"))
        )
        self.kernel = GatewayKernel(
            self.bus,
            tokens={spec.token: spec for spec in registry.specs()},
            enforce_token=bool(gw.get("enforce_token", True)),
        )
        self.plugin = self.kernel.load_from_config([entry])[0]
        self.kernel.register(self.plugin)

    async def start(self) -> None:
        await self.kernel.start()  # bus.on + plugin.start()
        await self.backend.drain()  # NATS drain -> 真正建立订阅

    async def stop(self) -> None:
        await self.kernel.stop()


async def run_worker(
    config: dict[str, Any],
    plugin_name: str,
    *,
    client: Any | None = None,
    backend: Any | None = None,
) -> GatewayWorker:
    worker = GatewayWorker(config, plugin_name, client=client, backend=backend)
    await worker.start()
    return worker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vxbot gateway 单插件独立进程")
    parser.add_argument("--config", required=True, help="vxbot config.json 路径")
    parser.add_argument("--plugin", required=True, help="插件 name 或类名（须在 config.gateway.plugins 中）")
    args = parser.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    worker = GatewayWorker(cfg, args.plugin)
    asyncio.run(worker.start())
    return 0


if __name__ == "__main__":  # pragma: no cover - 模块入口
    raise SystemExit(main())
