"""GatewayKernel：gateway 插件内核（issue #53 P0 地基）。

职责（对齐 #53 内核定义）：
- 插件发现导入（fail-closed）：config.plugins 逐条加载，spec 非法 / 导入失败 /
  契约不符 / 重名一律拒绝整个内核启动；
- priority 启动排序：eventsource 10 先于 transducer 100（内核自身 0）；
- 角色校验：role 必须是 eventsource / transducer；
- 出口白名单：插件产出的信封 topic 不在 allowed_publish 内则拒绝发布，
  并发 gateway.audit 审计事件落库（决策 5）；
- 工具冲突检测：插件名重复拒启（工具级冲突检测在 McpGateway P2 落地）；
- 健康聚合：plugin.started / plugin.failed 事件落库，status() 供巡检；
- token 校验：authorize() 按 TokenSpec fail-closed 校验（决策 10）。

与现有机制的关系：长在 BusPlugin + EventBus + config.plugins 之上，内核只
接管 gateway 化插件的订阅（listen）与出口（白名单 publish），存量插件与
旧 API 完全不受影响。
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from typing import Any

from vxbot.bus.backends.nats import attach_nats_bridge

from ..bus import EventBus, EventEnvelope
from .contract import (
    TOPIC_GATEWAY_AUDIT,
    TOPIC_PLUGIN_FAILED,
    TOPIC_PLUGIN_STARTED,
    VALID_ROLES,
    GatewayEnvelope,
    GatewayPlugin,
    TokenSpec,
)
from .jobrunner import TOPIC_OUTBOUND_NOTIFY
from .tokens import hash_token

# 入站/能力调用/出站投递三处强校验 token（决策 10，fail-closed）
ENFORCED_TOPICS = frozenset(
    {
        TOPIC_OUTBOUND_NOTIFY,
        "im.message",
        "agent.request",
        "session.steer",
        "session.queue",
        "session.compact",
        "tool.search",
        "tool.describe",
        "tool.call",
    }
)

logger = logging.getLogger(__name__)


class GatewayConfigError(Exception):
    """内核配置/契约错误：fail-closed，拒绝启动（决策 1）。"""


@dataclass
class PluginRecord:
    """已注册插件的运行时记录：实例 + 健康状态。"""

    plugin: GatewayPlugin
    health: str = "loaded"  # loaded -> started / failed

    def as_status(self) -> dict[str, Any]:
        """gateway status 巡检视图。"""
        p = self.plugin
        return {
            "name": p.name,
            "role": p.role,
            "priority": p.effective_priority(),
            "health": self.health,
            "listen": list(p.listen),
            "allowed_publish": list(p.allowed_publish),
        }


class GatewayKernel:
    """gateway 插件内核：加载、校验、订阅、白名单出口与健康聚合。"""

    def __init__(
        self,
        bus: EventBus,
        *,
        tokens: dict[str, TokenSpec] | None = None,
        enforce_token: bool = False,
    ) -> None:
        self.bus = bus
        attach_nats_bridge(bus)
        self.tokens: dict[str, TokenSpec] = dict(tokens or {})
        self.enforce_token = enforce_token  # True 时 dispatch/authorize 对信封强校验
        self.plugins: dict[str, PluginRecord] = {}
        self.tools: dict[str, str] = {}  # 工具名 -> owner（内建/插件；工具级冲突检测）
        self._listener_refs: dict[tuple[str, str], Any] = {}  # (name, topic) -> listener（stop 时按此 off）

    # -- 加载与校验 --------------------------------------------------------
    def load_from_config(self, plugins_cfg: list[dict[str, Any]] | None) -> list[GatewayPlugin]:
        """按 config.plugins（spec/enabled/options）加载 gateway 插件（fail-closed）。

        任一条目非法（spec 格式错、导入失败、非 GatewayPlugin、role 缺失/非法、
        重名）即抛 GatewayConfigError，整个内核拒绝启动；enabled=False 跳过。
        """
        loaded: list[GatewayPlugin] = []
        for item in plugins_cfg or []:
            spec = str(item.get("spec") or "").strip()
            if not spec or not item.get("enabled", True):
                continue
            options = dict(item.get("options") or {})
            module_path, _, cls_name = spec.partition(":")
            if not module_path or not cls_name:
                raise GatewayConfigError(f"插件 spec 格式错误（应为 module:Class）：{spec}")
            try:
                cls = getattr(importlib.import_module(module_path), cls_name)
            except Exception as exc:
                raise GatewayConfigError(f"插件导入失败（fail-closed）：{spec} -> {type(exc).__name__}: {exc}") from exc
            if not (isinstance(cls, type) and issubclass(cls, GatewayPlugin)):
                raise GatewayConfigError(f"插件必须继承 GatewayPlugin（契约不符）：{spec}")
            plugin = cls(self.bus, **options)
            self.validate_plugin(plugin, spec)
            self.register(plugin)
            loaded.append(plugin)
        return loaded

    def validate_plugin(self, plugin: GatewayPlugin, spec: str = "") -> None:
        """单插件契约校验：role / 重名。"""
        if not plugin.name:
            raise GatewayConfigError(f"插件缺少 name：{spec}")
        if plugin.role not in VALID_ROLES:
            raise GatewayConfigError(f"插件 role 非法（{plugin.role!r}，应为 {VALID_ROLES}）：{spec or plugin.name}")
        if plugin.name in self.plugins:
            raise GatewayConfigError(f"插件重名，拒启（工具冲突检测）：{plugin.name}")

    def register(self, plugin: GatewayPlugin) -> None:
        """登记插件记录（不订阅；订阅在 start 时按 listen 统一接管）。"""
        self.plugins[plugin.name] = PluginRecord(plugin=plugin)

    # -- 工具命名空间（McpGateway P2：同名拒启） ----------------------------
    def register_tool(self, name: str, owner: str) -> None:
        """登记工具名；与不同 owner 已登记的工具重名即抛错拒启。"""
        name = str(name or "").strip()
        if not name:
            raise GatewayConfigError("工具名不能为空")
        existing = self.tools.get(name)
        if existing is not None and existing != owner:
            raise GatewayConfigError(f"工具名冲突，拒启：{name}（{existing} vs {owner}）")
        self.tools[name] = owner

    def register_tools(self, names: list[str] | tuple[str, ...] | set[str], owner: str) -> None:
        """按 owner 批量登记工具名（同名不同 owner 整批拒绝，保持原子性）。"""
        cleaned = [str(n or "").strip() for n in names]
        if any(not n for n in cleaned):
            raise GatewayConfigError("工具名不能为空")
        conflicts = [n for n in cleaned if self.tools.get(n) not in (None, owner)]
        if conflicts:
            raise GatewayConfigError(f"工具名冲突，拒启：{', '.join(sorted(set(conflicts)))}（{owner}）")
        for n in cleaned:
            self.tools[n] = owner

    def is_tool_conflict(self, name: str, owner: str) -> bool:
        """判断工具名是否已被其他 owner 占用。"""
        existing = self.tools.get(str(name or ""))
        return existing is not None and existing != owner

    # -- 启动与停止 --------------------------------------------------------
    async def start(self) -> None:
        """按 priority 排序订阅 + 启动；健康事件落库，单插件失败不阻断其它插件。"""
        ordered = sorted(self.plugins.values(), key=lambda r: (r.plugin.effective_priority(), r.plugin.name))
        for record in ordered:
            plugin = record.plugin
            try:
                for topic in plugin.listen:
                    self.bus.on(topic, self._make_listener(plugin, topic))
                await plugin.start()
                record.health = "started"
                await self.bus.publish(
                    GatewayEnvelope(
                        topic=TOPIC_PLUGIN_STARTED,
                        payload={"name": plugin.name, "role": plugin.role, "priority": plugin.effective_priority()},
                        source="gateway",
                        event_kind="gateway.plugin",
                    )
                )
            except Exception as exc:  # noqa: BLE001 - 单插件失败不阻断其它插件
                record.health = "failed"
                logger.error(f"gateway 插件启动失败（{plugin.name}）：{type(exc).__name__}: {exc}")
                await self.bus.publish(
                    GatewayEnvelope(
                        topic=TOPIC_PLUGIN_FAILED,
                        payload={
                            "name": plugin.name,
                            "role": plugin.role,
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                        source="gateway",
                        event_kind="gateway.plugin",
                    )
                )
        await self.bus.drain()  # NATS backend 建立订阅以接收远端插件帧

    async def stop(self) -> None:
        """逆序停止全部插件并解除订阅。"""
        for record in sorted(self.plugins.values(), key=lambda r: (-r.plugin.effective_priority(), r.plugin.name)):
            plugin = record.plugin
            for topic in plugin.listen:
                self.bus.off(topic, self._listener_ref(plugin, topic))
            try:
                await plugin.stop()
            except Exception as exc:  # noqa: BLE001 - 停止失败不影响其它插件收尾
                logger.error(f"gateway 插件停止失败（{plugin.name}）：{type(exc).__name__}: {exc}")

    # -- 订阅与出口白名单 ---------------------------------------------------
    def _make_listener(self, plugin: GatewayPlugin, topic: str = ""):
        """为插件生成 listen topic 的监听器：入站 -> handle -> 白名单出口。"""

        async def _listener(event: Any) -> None:
            # 入站兼容：总线有 publish(envelope) 与 emit(topic, payload) 两种形态，
            # 遗留渠道（企微/邮件/Telegram/Webhook）走后者，统一适配成网关信封再进 handle。
            envelope = self._coerce_envelope(topic, event)
            # 入站鉴权只对「网关信封」生效（真·网关 provenance）。
            # 遗留总线事件（bus.emit(topic, payload)，如企微桥发的 im.message）是进程内可信来源：
            # 外部信任边界在渠道认证处（企微长连接鉴权），映射渠道（WeComChannel 等）会把
            # runtime token 盖进信封，随后在 dispatch() 出口与下游插件 authorize() 处强校验。
            # 若在此就对遗留入站做 token 校验，无 token 的遗留入站会被一律拒 ⇒
            # 网关接管 im.message 后每条用户消息都被 fail-closed 丢掉（UAT 实测故障）。
            if self.enforce_token and envelope.topic in ENFORCED_TOPICS and isinstance(event, GatewayEnvelope):
                payload = envelope.payload if isinstance(envelope.payload, dict) else {}
                target = str(payload.get("target") or payload.get("chatid") or "")
                try:
                    self.authorize(envelope, target=target, op=envelope.topic)
                except PermissionError as exc:
                    logger.warning(
                        f"gateway 入站鉴权已拒绝：plugin={plugin.name} topic={envelope.topic!r} reason={exc}"
                    )
                    await self.bus.publish(
                        GatewayEnvelope(
                            topic=TOPIC_GATEWAY_AUDIT,
                            payload={
                                "kind": "auth_denied",
                                "plugin": plugin.name,
                                "role": plugin.role,
                                "topic": envelope.topic,
                                "reason": str(exc),
                                "trace_id": envelope.trace_id,
                            },
                            source="gateway",
                            event_kind="gateway.audit",
                        )
                    )
                    return
            try:
                out = plugin.handle(envelope)
                if hasattr(out, "__await__"):
                    out = await out
            except Exception as exc:  # noqa: BLE001 - handler 异常不得拖垮总线
                logger.error(f"gateway 插件 handle 异常（{plugin.name}）：{type(exc).__name__}: {exc}")
                return
            await self.dispatch(plugin, out or [])

        _listener.__name__ = f"gateway_listener_{plugin.name}"
        self._listener_refs[(plugin.name, topic)] = _listener
        return _listener

    def _listener_ref(self, plugin: GatewayPlugin, topic: str = ""):
        return self._listener_refs.get((plugin.name, topic))

    def _coerce_envelope(self, topic: str, event: Any) -> GatewayEnvelope:
        """把总线上的任意入参统一成 GatewayEnvelope（payload 形态兜底）。"""
        if isinstance(event, GatewayEnvelope):
            return event
        if isinstance(event, EventEnvelope):
            return GatewayEnvelope(
                topic=event.topic or topic,
                payload=event.payload,
                source=event.source,
                target=event.target,
                reply_to=event.reply_to,
                correlation_id=event.correlation_id,
                scope=event.scope,
                event_kind=event.topic or topic,
                auth=dict(getattr(event, "auth", None) or {}),
                meta=dict(getattr(event, "meta", None) or {}),
            )
        return GatewayEnvelope(topic=topic, payload=event, source="bus", event_kind=topic)

    async def dispatch(self, plugin: GatewayPlugin, outbox: list[GatewayEnvelope]) -> None:
        """出口白名单 + token 强校验（决策 5/10）：拒绝落审计事件，其余发布。"""
        for env in outbox:
            denied = None
            if env.topic not in plugin.allowed_publish:
                denied = "出口白名单拒绝"
            elif self.enforce_token and env.topic in ENFORCED_TOPICS:
                target = str(env.payload.get("target") or env.payload.get("chatid") or "")
                try:
                    self.authorize(env, target=target, op=env.topic)
                except PermissionError as exc:
                    denied = str(exc)
            if denied is None:
                await self.bus.publish(env)
            else:
                logger.warning(f"gateway 出口已拒绝：plugin={plugin.name} topic={env.topic!r} reason={denied}")
                logger.warning(
                    f"gateway 越权 publish 已拒绝：plugin={plugin.name} topic={env.topic!r} "
                    f"allowed={list(plugin.allowed_publish)}"
                )
                await self.bus.publish(
                    GatewayEnvelope(
                        topic=TOPIC_GATEWAY_AUDIT,
                        payload={
                            "kind": "auth_denied"
                            if self.enforce_token
                            and env.topic in ENFORCED_TOPICS
                            and env.topic in plugin.allowed_publish
                            else "publish_denied",
                            "plugin": plugin.name,
                            "role": plugin.role,
                            "topic": env.topic,
                            "reason": denied,
                            "allowed_publish": list(plugin.allowed_publish),
                            "trace_id": env.trace_id,
                        },
                        source="gateway",
                        event_kind="gateway.audit",
                    )
                )

    # -- token 校验（决策 10，fail-closed）----------------------------------
    def authorize(self, env: GatewayEnvelope, *, target: str = "", op: str = "") -> None:
        """按信封 auth 里的 token 做 fail-closed 校验；不通过抛 PermissionError。

        - 无 token / 未知 token / 过期 / 越权 target / 越权 op 一律拒绝；
        - 内核未配置任何 token（registry 为空）时同样拒绝，避免裸奔。
        """
        token = str((env.auth or {}).get("token") or "")
        if not token:
            raise PermissionError("缺少 token（fail-closed）")
        spec = self.tokens.get(token)
        if spec is None:
            digest = hash_token(token)
            spec = next((c for c in self.tokens.values() if c.token == digest), None)
        if spec is None:
            raise PermissionError("未知 token（fail-closed）")
        reason = spec.validate(target=target, op=op)
        if reason:
            raise PermissionError(reason)

    # -- 巡检 ---------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        """gateway status：健康聚合视图（含 token 配置量，不含 token 明文）。"""
        return {
            "plugins": {name: record.as_status() for name, record in self.plugins.items()},
            "token_count": len(self.tokens),
            "enforce_token": self.enforce_token,
            "tools": dict(self.tools),
        }
