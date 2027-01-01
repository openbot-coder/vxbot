"""Gateway P1 会话能力（SessionOps，issue #53）：steer / queue / compact。

全部走总线与出口白名单；能力调用强鉴权（决策 10，fail-closed），
拒绝仅落 gateway.audit，不回业务结果、不泄露会话状态。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from ..bus import EventBus, EventEnvelope
from .contract import GatewayEnvelope, GatewayPlugin
from .jobrunner import TOPIC_GATEWAY_AUDIT

TOPIC_SESSION_STEER = "session.steer"
TOPIC_SESSION_QUEUE = "session.queue"
TOPIC_SESSION_COMPACT = "session.compact"
TOPIC_SESSION_RESULT = "session.result"

SESSION_CAPABILITIES = (TOPIC_SESSION_STEER, TOPIC_SESSION_QUEUE, TOPIC_SESSION_COMPACT)


@dataclass
class SessionState:
    """单会话能力状态：待注入 steer、任务队列、压缩请求。"""

    steers: deque[str] = field(default_factory=deque)
    queue: deque[Any] = field(default_factory=deque)
    compact_requested: bool = False


class SessionStore:
    """内存会话能力状态；按 scope 隔离。"""

    def __init__(self) -> None:
        self._sessions: dict[str, SessionState] = {}

    def state(self, scope: str) -> SessionState:
        return self._sessions.setdefault(scope, SessionState())

    def add_steer(self, scope: str, text: str) -> int:
        st = self.state(scope)
        st.steers.append(text)
        return len(st.steers)

    def pop_steers(self, scope: str) -> list[str]:
        st = self.state(scope)
        out = list(st.steers)
        st.steers.clear()
        return out

    def enqueue(self, scope: str, task: Any) -> int:
        st = self.state(scope)
        st.queue.append(task)
        return len(st.queue)

    def pop_task(self, scope: str) -> Any | None:
        st = self.state(scope)
        return st.queue.popleft() if st.queue else None

    def request_compact(self, scope: str) -> bool:
        st = self.state(scope)
        first = not st.compact_requested
        st.compact_requested = True
        return first

    def consume_compact(self, scope: str) -> bool:
        st = self.state(scope)
        was = st.compact_requested
        st.compact_requested = False
        return was


class SessionOps(GatewayPlugin):
    """会话能力 transducer：listen session.*，emit session.result / gateway.audit。"""

    name = "gateway.session_ops"
    role = "transducer"
    priority = 50  # 先于 AgentRunner（100）：steer/queue 入状态后即可被消费
    listen = SESSION_CAPABILITIES
    allowed_publish = (TOPIC_SESSION_RESULT, TOPIC_GATEWAY_AUDIT)

    def __init__(self, bus: EventBus, *, kernel: Any = None, store: SessionStore | None = None) -> None:
        super().__init__(bus)
        self.kernel = kernel
        self.store = store or SessionStore()

    def bind_kernel(self, kernel: Any) -> None:
        self.kernel = kernel

    def handle(self, envelope: EventEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        scope = str(
            envelope.scope  # type: ignore[attr-defined]
            or payload.get("scope")
            or payload.get("session_id")
            or payload.get("target")
            or ""
        )
        trace = envelope.correlation_id
        auth = dict(getattr(envelope, "auth", None) or {})

        # 能力调用强鉴权（fail-closed）：缺失/未知/越权 token 一律拒绝并只落审计
        if self.kernel is not None and getattr(self.kernel, "enforce_token", False):
            try:
                self.kernel.authorize(envelope, target=scope, op=envelope.topic)
            except PermissionError as exc:
                return [
                    self._audit(
                        "auth_denied",
                        {"op": envelope.topic, "scope": scope, "reason": str(exc), "trace_id": trace},
                    )
                ]

        if not scope:
            return [self._audit("session_scope_missing", {"op": envelope.topic, "trace_id": trace})]

        text = self._extract(payload)
        if envelope.topic == TOPIC_SESSION_STEER:
            depth = self.store.add_steer(scope, text)
            status, detail = "steered", {"depth": depth}
        elif envelope.topic == TOPIC_SESSION_QUEUE:
            task = payload.get("task") if "task" in payload else text
            depth = self.store.enqueue(scope, task)
            status, detail = "queued", {"depth": depth}
        else:  # TOPIC_SESSION_COMPACT
            first = self.store.request_compact(scope)
            status, detail = "compacted", {"requested": first}

        return [
            GatewayEnvelope(
                topic=TOPIC_SESSION_RESULT,
                payload={"status": status, "op": envelope.topic, "scope": scope, "trace_id": trace, **detail},
                source=self.name,
                correlation_id=trace,
                scope=scope,
                event_kind="session.result",
                auth=auth,
            )
        ]

    @staticmethod
    def _extract(payload: dict[str, Any]) -> str:
        value = payload.get("text") or payload.get("prompt") or payload.get("content") or ""
        return str(value).strip() if isinstance(value, str) else str(value)

    def _audit(self, kind: str, detail: dict[str, Any]) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_GATEWAY_AUDIT,
            payload={"kind": kind, "plugin": self.name, **detail},
            source=self.name,
            event_kind="gateway.audit",
        )
