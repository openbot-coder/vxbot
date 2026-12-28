"""Gateway P0 运行时装配（issue #53 验收④⑦）：bus + 内核 + 心跳 + token + 渠道。

- config.gateway.enabled=false（默认）→ 返回 None，零侵入；
- 心跳由 GatewayHeartbeat 周期发布 gateway.tick（tick_interval 默认 1.0s）；
- token 登记表落 state_dir/gateway_tokens.json（mode 600，仅存摘要）；
- 运行时出口 token 取自 VXBOT_GATEWAY_TOKEN 环境变量（不落 config.json），
  allowed_targets 白名单限制出站目标；sender 由 CLI 注入（生产为 WeComPlugin.send_text）。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from ..bus import EventBus
from ..config import Config
from .channel_wecom import Sender, WeComChannel
from .heartbeat import GatewayHeartbeat
from .kernel import GatewayKernel
from .tokens import TokenRegistry

ENV_GATEWAY_TOKEN = "VXBOT_GATEWAY_TOKEN"


class GatewayRuntime:
    """Gateway 运行时；由 CLI build_plugins 挂在 bus.gateway，serve 负责 start/stop。"""

    def __init__(
        self,
        kernel: GatewayKernel,
        heartbeat: GatewayHeartbeat,
        registry: TokenRegistry,
        *,
        task: asyncio.Task[None] | None = None,
    ) -> None:
        self.kernel = kernel
        self.heartbeat = heartbeat
        self.registry = registry
        self.task = task

    @property
    def plugin_names(self) -> tuple[str, ...]:
        """内核已加载插件名（CLI 旧加载器据此跳过，避免重复挂载）。"""
        return tuple(self.kernel.plugins)

    async def start(self) -> None:
        """启动内核插件并拉起心跳任务。"""
        await self.kernel.start()
        self.task = asyncio.create_task(self.heartbeat.run(), name="gateway-heartbeat")

    async def stop(self) -> None:
        """停止心跳与内核（幂等）。"""
        self.heartbeat.stop()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        await self.kernel.stop()

    def status(self) -> dict[str, Any]:
        """健康聚合视图（绝不含 token 明文/摘要）。"""
        return {
            "running": bool(self.task is not None and not self.task.done()),
            "kernel": self.kernel.status(),
            "heartbeat": {"interval": self.heartbeat.interval, "seq": self.heartbeat.seq},
            "tokens": self.registry.list_entries(),
        }


def build_gateway_runtime(
    cfg: Config,
    bus: EventBus,
    *,
    sender: Sender | None = None,
    runtime_token: str | None = None,
    im_factory: Any = None,
) -> GatewayRuntime | None:
    """按 cfg.gateway 装配运行时；未启用返回 None（默认零侵入）。"""
    options = getattr(cfg, "gateway", None) or {}
    if not options.get("enabled"):
        return None
    registry = TokenRegistry(Path(cfg.state_dir) / str(options.get("token_file", "gateway_tokens.json")))
    kernel = GatewayKernel(
        bus,
        tokens={spec.token: spec for spec in registry.specs()},
        enforce_token=bool(options.get("enforce_token", True)),
    )
    kernel.load_from_config(list(options.get("plugins") or []))
    # P1 装配：向插件注入内核与会话状态（插件未配置时零影响）
    plugin_map = {name: rec.plugin for name, rec in kernel.plugins.items()}
    for plugin in plugin_map.values():
        if hasattr(plugin, "bind_kernel"):
            plugin.bind_kernel(kernel)
    agent = plugin_map.get("gateway.agent_runner")
    sessions = plugin_map.get("gateway.session_ops")
    if agent is not None:
        if hasattr(agent, "bind_config"):
            agent.bind_config(cfg)
        if im_factory is not None and hasattr(agent, "bind_im_factory"):
            agent.bind_im_factory(im_factory)  # ask_user_question / send_user_file 的会话通道
        if not getattr(agent, "runtime_token", ""):
            agent.runtime_token = runtime_token
        if sessions is not None and hasattr(agent, "bind_session_ops"):
            agent.bind_session_ops(sessions)
    token = runtime_token if runtime_token is not None else os.environ.get(ENV_GATEWAY_TOKEN, "")
    targets = tuple(str(t) for t in (options.get("allowed_targets") or ()))
    if options.get("wecom_channel"):
        # scope 前缀与遗留链路口径一致（f"{wecom_bot_id}:{chat}"），保证切网关后同一会话历史不断
        scope_prefix = str(getattr(cfg, "wecom_bot_id", "") or "wecom")
        kernel.register(
            WeComChannel(bus, sender=sender, token=token, allowed_targets=targets, scope_prefix=scope_prefix)
        )
    heartbeat = GatewayHeartbeat(bus, interval=float(options.get("tick_interval", 1.0)))
    return GatewayRuntime(kernel, heartbeat, registry)
