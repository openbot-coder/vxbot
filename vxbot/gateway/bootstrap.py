"""Gateway 运行时装配（issue #53 / #67）：bus + 内核 + 心跳 + token + 渠道。

issue #67 起 gateway 是**唯一运行形态**（与 CodeMode 工具层绑定），不再有
`gateway.enabled` 开关、不再从 `config.json` 读 `gateway` 段（存量字段一律忽略）：

- 内核固定加载 `session_ops` + `agent_runner` + `script_scheduler` + `script_jobrunner`
  （IM/AgentRunner 唯一入口；脚本定时任务由 gateway.tick 触发）；
- 企微渠道（`gateway.wecom`）在注入 sender 时注册，负责入站映射与出站发送；
- 心跳由 GatewayHeartbeat 周期发布 gateway.tick（默认 1.0s）；
- token 登记表落 state_dir/gateway_tokens.json（mode 600，仅存摘要）；
- 运行时出口 token 取自 VXBOT_GATEWAY_TOKEN 环境变量（不落 config.json），
  入站/出站 fail-closed 强校验；企微渠道的入站信封与 agent.runtime_token 同源取
  该 token（issue #72：硬编码空串会让每条企微消息被出口 fail-closed 拒掉）。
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
from .script_schedule import (
    ScheduleJobRegistry,
    _bind_registry,
)
from .tokens import TokenRegistry

ENV_GATEWAY_TOKEN = "VXBOT_GATEWAY_TOKEN"
TOKEN_FILE = "gateway_tokens.json"
TICK_INTERVAL = 1.0

# 唯一形态固定的内核插件清单。
# session_ops 先于 agent_runner；script_scheduler 听 gateway.tick，
# script_jobrunner 执行 schedule_job 落地的脚本任务。
PLUGIN_SPECS: tuple[tuple[str, str], ...] = (
    ("vxbot.gateway.session_ops", "SessionOps"),
    ("vxbot.gateway.agent_runner", "AgentRunner"),
    ("vxbot.gateway.script_schedule", "GatewayScriptJobScheduler"),
    ("vxbot.gateway.script_schedule", "GatewayScriptJobRunner"),
)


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
        """内核已加载插件名。"""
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
    im_factory: Any = None,
    event_store: Any = None,
) -> GatewayRuntime:
    """装配唯一形态的 gateway 运行时（无开关分支，调用即启用）。"""
    registry = TokenRegistry(Path(cfg.state_dir) / TOKEN_FILE)
    # 运行时 token 单一来源：插件出站（agent_runner）与渠道入站（WeComChannel）同源，
    # 保持 fail-closed 不放宽（issue #72）。
    runtime_token = os.environ.get(ENV_GATEWAY_TOKEN, "")
    kernel = GatewayKernel(
        bus,
        tokens={spec.token: spec for spec in registry.specs()},
        enforce_token=True,
    )
    workdir = Path(getattr(cfg, "workdir", ".") or ".")
    job_registry = ScheduleJobRegistry(workdir=workdir, store=event_store)
    _bind_registry(job_registry)
    bus.schedule_registry = job_registry  # type: ignore[attr-defined]
    plugin_cfgs: list[dict[str, Any]] = [{"spec": f"{mod}:{cls}"} for mod, cls in PLUGIN_SPECS]
    for item in plugin_cfgs:
        spec = item["spec"]
        if spec.endswith("GatewayScriptJobScheduler"):
            item["options"] = {"registry": job_registry}
        elif spec.endswith("GatewayScriptJobRunner"):
            item["options"] = {"registry": job_registry, "runtime_token": runtime_token}
    kernel.load_from_config(plugin_cfgs)
    # 向插件注入内核与会话状态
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
    if sender is not None:
        # scope 前缀与企微桥一致（f"{wecom_bot_id}:{chat}"），保证同一会话历史不断
        scope_prefix = str(getattr(cfg, "wecom_bot_id", "") or "wecom")
        kernel.register(
            WeComChannel(bus, sender=sender, token=runtime_token, allowed_targets=(), scope_prefix=scope_prefix)
        )
    heartbeat = GatewayHeartbeat(bus, interval=TICK_INTERVAL)
    return GatewayRuntime(kernel, heartbeat, registry)
