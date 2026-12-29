"""Gateway 契约层：统一信封扩展、插件契约基类与 token 规格。

对齐 issue #53 决策 2/3/4/5/10：

- GatewayEnvelope 在现有 EventEnvelope 上扩展 event_kind / auth / meta，
  trace_id 复用 correlation_id（全链路贯穿可回放），event_source 复用 source；
- GatewayPlugin 是 gateway 化插件的契约基类：role + listen + priority +
  handle(env) -> list[GatewayEnvelope] + 出口白名单 allowed_publish（缺省无出口）；
- TokenSpec 是出口 token 制的最小规格：绑定 allowed_targets + allowed_ops +
  有效期，校验 fail-closed（无 token / 未知 token / 过期 / 越权 target / 越权 op
  一律拒绝）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from ..bus import BusPlugin, EventEnvelope

ROLE_EVENTSOURCE = "eventsource"  # 外部世界↔总线桥（sink 为其回程面），如 Channel/Scheduler
ROLE_TRANSDUCER = "transducer"  # 总线内内容处理器，如 AgentRunner/JobRunner/McpGateway

VALID_ROLES = (ROLE_EVENTSOURCE, ROLE_TRANSDUCER)

# 默认启动优先级（决策：内核 0 / Channel 等 eventsource 10 / 其余 100）
DEFAULT_PRIORITY = {ROLE_EVENTSOURCE: 10, ROLE_TRANSDUCER: 100}

# gateway 审计 topic：越权 publish / 健康事件经内核发布并落库（内核自身不受白名单限制）
TOPIC_GATEWAY_AUDIT = "gateway.audit"
TOPIC_PLUGIN_STARTED = "gateway.plugin.started"
TOPIC_PLUGIN_FAILED = "gateway.plugin.failed"


@dataclass
class GatewayEnvelope(EventEnvelope):
    """统一信封（决策 4）：在 EventEnvelope 上扩展 gateway 语义字段。

    - event_kind：im.message / schedule.fired / agent.request / tool.call /
      tool.result / task.completed / task.error / outbound / session.* 等；
    - auth：入站/能力调用/出站三处 token 校验的凭据载体（决策 10）；
    - meta：跨插件传递的扩展元数据（脱敏由 eventsource 负责）。
    trace_id / event_source 直接映射父类 correlation_id / source，落库与
    NATS 序列化沿用 EventEnvelope 形态，无需适配。
    """

    event_kind: str = ""
    auth: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def trace_id(self) -> str:
        """全链路贯穿的追踪 ID（复用 correlation_id，保证 events.db 可回放）。"""
        return self.correlation_id

    @trace_id.setter
    def trace_id(self, value: str) -> None:
        self.correlation_id = value

    @property
    def event_source(self) -> str:
        """事件来源插件/渠道标识（复用父类 source 字段）。"""
        return self.source

    @event_source.setter
    def event_source(self, value: str) -> None:
        self.source = value


@dataclass
class TokenSpec:
    """出口 token 规格（决策 10）：绑定允许目标 + 允许操作 + 有效期。

    validate() 为 fail-closed 校验：任一条件不满足即返回拒绝原因；
    无 token / 未知 token 由调用方（内核 authorize）先行拒绝。
    """

    token: str
    allowed_targets: tuple[str, ...] = ()
    allowed_ops: tuple[str, ...] = ()
    expires_at: float | None = None

    def validate(
        self,
        *,
        target: str = "",
        op: str = "",
        now: float | None = None,
    ) -> str | None:
        """校验 token 使用资格：返回 None 表示通过，否则返回拒绝原因文案。"""
        if self.expires_at is not None and (now if now is not None else time.time()) >= self.expires_at:
            return "token 已过期"
        if target and self.allowed_targets and target not in self.allowed_targets:
            return f"token 不允许目标 {target!r}"
        if op and self.allowed_ops and op not in self.allowed_ops:
            return f"token 不允许操作 {op!r}"
        return None


class GatewayPlugin(BusPlugin):
    """gateway 插件契约基类（决策 2/3/5）。

    与 BusPlugin 的差异：
    - 契约字段：role（必填，内核校验）、listen（内核按此订阅）、priority
      （None 时按 role 取默认）、allowed_publish（出口白名单，缺省无出口）；
    - handle 约定返回 list[GatewayEnvelope]（产出的出站信封），由内核统一
      校验白名单后 publish；返回 None 视为空列表以兼容旧式实现。

    内核不调用 BusPlugin.attach（topics 机制由 listen 取代），订阅由内核接管。
    """

    role: str = ""
    listen: tuple[str, ...] = ()
    priority: int | None = None
    allowed_publish: tuple[str, ...] = ()

    def effective_priority(self) -> int:
        """启动优先级：显式声明优先，否则按 role 默认（eventsource 10 / transducer 100）。"""
        if self.priority is not None:
            return self.priority
        return DEFAULT_PRIORITY.get(self.role, DEFAULT_PRIORITY[ROLE_TRANSDUCER])

    def handle(self, envelope: EventEnvelope) -> list[GatewayEnvelope]:
        """处理入站信封并产出出站信封列表；子类按 topic 分发覆盖。"""
        return []


@dataclass
class AgentEvent:
    """企微桥 agent.progress 事件载荷（msgid 关联气泡，event 为进度字典）。"""

    msgid: str
    event: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResult:
    """企微桥 agent.result 事件载荷（msgid 关联气泡，text 为最终答案）。"""

    msgid: str
    text: str = ""
