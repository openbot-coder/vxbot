"""P3 ACP client 委托插件（基于 vxquant/acpclient，深度限制 1 层）。

契约：
- 消费 `agent.delegate`（或 `agent.request`），通过 `acpclient.ACPClient` 拉起
  外部 ACP agent 子进程，执行 initialize / session/new / session/prompt 并回收文本；
- 深度护栏：`meta.delegate_depth >= 1`、自引用 source 或 `acp_delegate_chain` 标记
  一律拒绝派生，落 `gateway.audit(kind="acp_depth_denied")` + `task.error`，
  绝不再拉起子进程（深度限制 1 层，防止无限递归委托）；
- 出站 `task.completed` / `task.error` / `gateway.audit` 及可选 `outbound.notify`
  均经 GatewayKernel 出口白名单与 token scope 校验（auth 沿用入站信封）；
- 依赖 `acpclient` 为可选延迟导入，未安装时 fail-closed 并落审计。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from .channel_base import sanitize
from .contract import GatewayEnvelope, GatewayPlugin
from .jobrunner import TOPIC_GATEWAY_AUDIT

logger = logging.getLogger(__name__)

TOPIC_AGENT_DELEGATE = "agent.delegate"
TOPIC_AGENT_REQUEST = "agent.request"
TOPIC_TASK_COMPLETED = "task.completed"
TOPIC_TASK_ERROR = "task.error"
TOPIC_OUTBOUND_NOTIFY = "outbound.notify"
MAX_DELEGATE_DEPTH = 1

ClientFactory = Callable[..., Any]


def _default_client_factory(cmd: list[str], cwd: str, transport: str) -> Any:
    try:
        from acpclient import ACPClient
    except ImportError as exc:
        raise RuntimeError("acpclient 未安装，ACP 委托不可用（fail-closed）") from exc
    return ACPClient(cmd=cmd, cwd=cwd, transport=transport)


def _audit(
    kind: str,
    *,
    trace_id: str,
    detail: str,
    ok: bool,
    depth: int,
) -> GatewayEnvelope:
    return GatewayEnvelope(
        topic=TOPIC_GATEWAY_AUDIT,
        payload={
            "kind": kind,
            "plugin": "gateway.acp_client",
            "depth": depth,
            "max_depth": MAX_DELEGATE_DEPTH,
            "ok": ok,
            "detail": sanitize(detail),
            "trace_id": trace_id,
        },
        source="gateway.acp_client",
        event_kind=TOPIC_GATEWAY_AUDIT,
        correlation_id=trace_id,
    )


def _update_text(params: Any) -> str:
    """兼容 acpclient 的 session/update 通知与简化测试负载。"""
    if isinstance(params, dict):
        update = params.get("update")
        if isinstance(update, dict):
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                return str(content.get("text", ""))
        return str(params.get("text", ""))
    return ""


class AcpClientDelegate(GatewayPlugin):
    """ACP client 委托（1 层深度）；纯增行配置即可启用。"""

    role = "transducer"
    priority = 35
    listen = (TOPIC_AGENT_DELEGATE, TOPIC_AGENT_REQUEST)
    allowed_publish = (
        TOPIC_TASK_COMPLETED,
        TOPIC_TASK_ERROR,
        TOPIC_GATEWAY_AUDIT,
        TOPIC_OUTBOUND_NOTIFY,
    )

    def __init__(
        self,
        bus: Any,
        *,
        cmd: tuple[str, ...] | list[str] = ("opencode", "acp"),
        cwd: str = ".",
        transport: str = "ndjson",
        timeout: float = 120.0,
        client_factory: ClientFactory | None = None,
        token: str = "",
    ) -> None:
        super().__init__(bus)
        self.name = "gateway.acp_client"
        self.cmd = list(cmd)
        self.cwd = cwd
        self.transport = transport
        self.timeout = timeout
        self.client_factory = client_factory or _default_client_factory
        self.token = token

    # -- 深度护栏 -----------------------------------------------------------
    @staticmethod
    def _depth_of(envelope: GatewayEnvelope) -> int:
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        try:
            return int((envelope.meta or {}).get("delegate_depth", payload.get("delegate_depth", 0)))
        except (TypeError, ValueError):
            return MAX_DELEGATE_DEPTH  # 非法深度按越界 fail-closed

    def _deny(self, envelope: GatewayEnvelope, depth: int, reason: str) -> list[GatewayEnvelope]:
        trace = envelope.trace_id
        return [
            _audit("acp_depth_denied", trace_id=trace, detail=reason, ok=False, depth=depth),
            GatewayEnvelope(
                topic=TOPIC_TASK_ERROR,
                payload={"error": reason, "delegate_depth": depth, "trace_id": trace},
                source=self.name,
                event_kind=TOPIC_TASK_ERROR,
                correlation_id=trace,
                meta={"gateway": "acp_client", "delegate_depth": depth},
            ),
        ]

    # -- ACP 执行 -----------------------------------------------------------
    def _run_acp(self, envelope: GatewayEnvelope, depth: int) -> list[GatewayEnvelope]:
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        prompt = str(payload.get("prompt") or payload.get("text") or "")
        trace = envelope.trace_id
        if not prompt.strip():
            return [
                _audit("acp_delegate_error", trace_id=trace, detail="空 prompt", ok=False, depth=depth),
                GatewayEnvelope(
                    topic=TOPIC_TASK_ERROR,
                    payload={"error": "空 prompt", "trace_id": trace},
                    source=self.name,
                    event_kind=TOPIC_TASK_ERROR,
                    correlation_id=trace,
                ),
            ]
        client = None
        chunks: list[str] = []
        outbox: list[GatewayEnvelope] = []
        try:
            client = self.client_factory(self.cmd, self.cwd, self.transport)
            client.register_notification_handler(
                lambda method, params: chunks.append(_update_text(params))
                if method == "session/update"
                else None
            )
            client.start()
            client.initialize()
            session_id = client.session_new(self.cwd)
            result = client.session_prompt(
                session_id,
                [{"type": "text", "text": prompt}],
                timeout=self.timeout,
            )
            text = str((result or {}).get("text") or "".join(chunks))
            outbox.append(
                GatewayEnvelope(
                    topic=TOPIC_TASK_COMPLETED,
                    payload={
                        "text": text,
                        "session_id": session_id,
                        "delegate_depth": depth + 1,
                        "trace_id": trace,
                    },
                    source=self.name,
                    event_kind=TOPIC_TASK_COMPLETED,
                    correlation_id=trace,
                    auth=envelope.auth,
                    meta={"gateway": "acp_client", "delegate_depth": depth + 1, "acp_delegate_chain": True},
                )
            )
            reply_to = str(payload.get("reply_target") or "")
            if reply_to:
                outbox.append(
                    GatewayEnvelope(
                        topic=TOPIC_OUTBOUND_NOTIFY,
                        payload={"target": reply_to, "text": text},
                        source=self.name,
                        target=reply_to,
                        event_kind=TOPIC_OUTBOUND_NOTIFY,
                        auth=envelope.auth or {"token": self.token},
                        correlation_id=trace,
                        meta={"gateway": "acp_client", "delegate_depth": depth + 1},
                    )
                )
            outbox.append(
                _audit("acp_delegate", trace_id=trace, detail=f"session={session_id}", ok=True, depth=depth)
            )
        except Exception as exc:  # noqa: BLE001 - 外部 agent 异常不拖垮总线
            err = f"{type(exc).__name__}: {exc}"
            logger.warning("ACP 委托失败：%s", err)
            outbox = [
                _audit("acp_delegate_error", trace_id=trace, detail=err, ok=False, depth=depth),
                GatewayEnvelope(
                    topic=TOPIC_TASK_ERROR,
                    payload={"error": sanitize(err), "trace_id": trace},
                    source=self.name,
                    event_kind=TOPIC_TASK_ERROR,
                    correlation_id=trace,
                ),
            ]
        finally:
            if callable(getattr(client, "close", None)):
                client.close()
        return outbox

    async def handle(self, envelope: GatewayEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        depth = self._depth_of(envelope)
        if (
            depth >= MAX_DELEGATE_DEPTH
            or envelope.source == self.name
            or (envelope.meta or {}).get("acp_delegate_chain")
        ):
            return self._deny(envelope, depth, f"ACP 委托深度超过 {MAX_DELEGATE_DEPTH} 层（含环回）")
        return await asyncio.to_thread(self._run_acp, envelope, depth)
