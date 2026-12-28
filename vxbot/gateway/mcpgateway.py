"""McpGateway：MCP over stdio 工具网关（issue #53 P2 GitHub 试点）。

契约对齐：
- 总线三件套：tool.search / tool.describe / tool.call → tool.result + gateway.audit；
- MCP stdio JSON-RPC 2.0：initialize → tools/list → tools/call；
- 工具名冲突检测：与内核内建工具/保留名或其他插件发现的工具同名即拒启；
- 结果上限 32KB（UTF-8 字节安全截断，truncated=true + original_bytes）；
- token 强校验（fail-closed）与 trace_id 贯穿（落 tool.result / gateway.audit）。

未配置 command/client 时插件为纯空转（零影响），不拉起任何外部进程。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

from ..bus import EventBus, EventEnvelope
from .contract import (
    ROLE_TRANSDUCER,
    TOPIC_GATEWAY_AUDIT,
    GatewayEnvelope,
    GatewayPlugin,
)

NAME = "gateway.mcp_gateway"
TOPIC_TOOL_SEARCH = "tool.search"
TOPIC_TOOL_DESCRIBE = "tool.describe"
TOPIC_TOOL_CALL = "tool.call"
TOPIC_TOOL_RESULT = "tool.result"

DEFAULT_MAX_RESULT_BYTES = 32 * 1024  # 32KB（issue #53 验收）
DEFAULT_TIMEOUT = 30.0
DEFAULT_STDIO_LIMIT = 8 * 1024 * 1024  # asyncio 默认 64KB 会导致大 MCP 工具结果断流

# 内核内建工具名（vxbot/agent/tools）+ 总线保留名：MCP 工具不得同名
BUILTIN_TOOL_NAMES = frozenset(
    {
        "list_dir",
        "read_file",
        "glob_files",
        "grep_files",
        "write_file",
        "str_replace",
        "ask",
        "send_file",
        "run_command",
        "web_search",
        "web_fetch",
        TOPIC_TOOL_SEARCH,
        TOPIC_TOOL_DESCRIBE,
        TOPIC_TOOL_CALL,
    }
)

logger = logging.getLogger(__name__)


class MCPClientError(Exception):
    """MCP stdio 协议/进程异常。"""


class ToolConflictError(Exception):
    """MCP 工具与内核已有工具重名，拒绝启动（issue #53 P2 验收）。"""


def truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int]:
    """按 UTF-8 字节上限安全截断，返回 (文本, 是否截断, 原始字节数)。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False, len(raw)
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True, len(raw)


@dataclass
class ToolInfo:
    """MCP tools/list 条目。"""

    name: str
    description: str = ""
    inputSchema: dict[str, Any] = field(default_factory=dict)


class MCPStdioClient:
    """最小 MCP over stdio JSON-RPC 2.0 客户端（asyncio 子进程）。"""

    def __init__(
        self,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        limit: int = DEFAULT_STDIO_LIMIT,
    ) -> None:
        self.command = list(command)
        self.env = env
        self.timeout = timeout
        self.limit = limit
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._seq = 0

    async def start(self) -> list[ToolInfo]:
        """拉起 MCP stdio 服务，完成 initialize 握手并返回工具目录。"""
        if not self.command:
            raise MCPClientError("MCP command 不能为空")
        env = {**os.environ, **(self.env or {})}
        try:
            self._proc = await asyncio.create_subprocess_exec(
                *self.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                limit=self.limit,
            )
        except OSError as exc:
            raise MCPClientError(f"MCP 进程启动失败：{exc}") from exc
        self._reader = asyncio.create_task(self._read_loop(), name="mcp-stdio-reader")
        await self._request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "vxbot-gateway", "version": "1.1"},
            },
        )
        await self._notify("notifications/initialized", {})
        result = await self._request("tools/list", {})
        tools = result.get("tools") or []
        return [
            ToolInfo(
                name=str(t.get("name") or ""),
                description=str(t.get("description") or ""),
                inputSchema=dict(t.get("inputSchema") or {}),
            )
            for t in tools
            if isinstance(t, dict) and t.get("name")
        ]

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """调用 MCP tools/call，返回 result 字典。"""
        result = await self._request("tools/call", {"name": name, "arguments": arguments or {}})
        return dict(result)

    async def stop(self) -> None:
        """终止 MCP 子进程并清理等待中的请求（幂等）。"""
        proc, self._proc = self._proc, None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(MCPClientError("MCP 客户端已停止"))
        self._pending.clear()
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    proc.kill()
                    await proc.wait()
                except ProcessLookupError:
                    pass

    # -- JSON-RPC 帧 --------------------------------------------------------
    async def _write(self, frame: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise MCPClientError("MCP 进程未启动")
        try:
            self._proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise MCPClientError(f"MCP stdio 写入失败：{exc}") from exc

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        await self._write({"jsonrpc": "2.0", "method": method, "params": params})

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            msg = await asyncio.wait_for(fut, timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            raise MCPClientError(f"MCP 请求超时：{method}") from exc
        finally:
            self._pending.pop(req_id, None)
        if "error" in msg:
            err = msg["error"]
            raise MCPClientError(f"MCP 错误（{method}）：{err}")
        return dict(msg.get("result") or {})

    async def _read_loop(self) -> None:
        proc = self._proc
        try:
            if proc is None or proc.stdout is None:
                return
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if not isinstance(msg, dict):
                    continue
                req_id = msg.get("id")
                fut = self._pending.get(req_id) if isinstance(req_id, int) else None
                if fut is not None and not fut.done():
                    fut.set_result(msg)
        except Exception as exc:  # noqa: BLE001 - EOF/取消时收尾所有等待者
            err = exc
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(
                        MCPClientError(f"MCP stdio 读取中断：{type(err).__name__ if 'err' in locals() else 'EOF'}")
                    )
            self._pending.clear()


class McpGateway(GatewayPlugin):
    """总线 ↔ MCP 工具网关（transducer，listen tool.*，出口 tool.result / gateway.audit）。"""

    name = NAME
    role = ROLE_TRANSDUCER
    listen = (TOPIC_TOOL_SEARCH, TOPIC_TOOL_DESCRIBE, TOPIC_TOOL_CALL)
    allowed_publish = (TOPIC_TOOL_RESULT, TOPIC_GATEWAY_AUDIT)
    priority = 100

    def __init__(
        self,
        bus: EventBus,
        *,
        command: list[str] | None = None,
        env: dict[str, str] | None = None,
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        timeout: float = DEFAULT_TIMEOUT,
        client: Any | None = None,
    ) -> None:
        super().__init__(bus)
        self.kernel: Any = None
        self.command = list(command) if command else []
        self.env = env
        self.max_result_bytes = max_result_bytes
        self.timeout = timeout
        self._client = client
        self._tools: dict[str, ToolInfo] = {}

    @property
    def client(self) -> Any | None:
        return self._client

    def bind_kernel(self, kernel: Any) -> None:
        """注入内核并登记内建/保留工具名（工具级冲突检测）。"""
        self.kernel = kernel
        if kernel is not None and hasattr(kernel, "register_tools"):
            kernel.register_tools(sorted(BUILTIN_TOOL_NAMES), owner="builtin")

    async def start(self) -> None:
        """发现 MCP 工具目录并做冲突校验；未配置后端时零影响。"""
        if self._client is None and not self.command:
            return
        client = self._client or MCPStdioClient(self.command, env=self.env, timeout=self.timeout)
        if self.kernel is not None:
            self.bind_kernel(self.kernel)  # 幂等：确保内建/保留工具名已登记
        try:
            discovered = await client.start() if hasattr(client, "start") else await client.tools()
            names = [t.name for t in discovered]
            if self.kernel is not None:
                conflicts = [n for n in names if self.kernel.is_tool_conflict(n, self.name)]
                if conflicts:
                    raise ToolConflictError(f"MCP 工具名冲突，拒启：{', '.join(conflicts)}")
                self.kernel.register_tools(names, owner=self.name)
            for tool in discovered:
                self._tools[tool.name] = tool
        except Exception:
            if hasattr(client, "stop"):
                await client.stop()
            raise
        self._client = client

    async def stop(self) -> None:
        """停止 MCP 客户端（幂等）。"""
        client, self._client = self._client, None
        self._tools.clear()
        if client is not None and hasattr(client, "stop"):
            await client.stop()

    # -- 契约入口 -----------------------------------------------------------
    async def handle(self, envelope: EventEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        if envelope.topic not in self.listen:
            return []
        if self.kernel is not None and getattr(self.kernel, "enforce_token", False):
            try:
                self.kernel.authorize(envelope, target="", op=envelope.topic)
            except PermissionError as exc:
                return [self._audit("auth_denied", envelope, reason=str(exc))]

        payload = dict(envelope.payload or {})
        if envelope.topic == TOPIC_TOOL_SEARCH:
            return self._search(envelope, payload)
        if envelope.topic == TOPIC_TOOL_DESCRIBE:
            return self._describe(envelope, payload)
        return await self._call(envelope, payload)

    def _search(self, env: EventEnvelope, payload: dict[str, Any]) -> list[GatewayEnvelope]:
        query = str(payload.get("query") or "").strip().lower()
        limit = max(1, int(payload.get("limit") or 50))
        items = [
            {"name": t.name, "description": t.description}
            for t in self._tools.values()
            if not query or query in t.name.lower() or query in t.description.lower()
        ][:limit]
        return [
            self._result(
                env,
                {"kind": "search", "query": query, "tools": items, "count": len(items)},
            ),
            self._audit("tool.search", env, count=len(items)),
        ]

    def _describe(self, env: EventEnvelope, payload: dict[str, Any]) -> list[GatewayEnvelope]:
        name = str(payload.get("name") or "")
        tool = self._tools.get(name)
        if tool is None:
            return [
                self._result(env, {"kind": "error", "error": "unknown_tool", "name": name}),
                self._audit("tool_describe_unknown", env, name=name),
            ]
        return [
            self._result(
                env,
                {
                    "kind": "describe",
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.inputSchema,
                },
            ),
            self._audit("tool.describe", env, name=name),
        ]

    async def _call(self, env: EventEnvelope, payload: dict[str, Any]) -> list[GatewayEnvelope]:
        name = str(payload.get("name") or "")
        if self.kernel is not None and hasattr(self.kernel, "is_tool_conflict"):
            if self.kernel.is_tool_conflict(name, self.name):
                return [
                    self._result(env, {"kind": "error", "error": "tool_conflict", "name": name}),
                    self._audit("tool_conflict_denied", env, name=name),
                ]
        if name not in self._tools or self._client is None:
            return [
                self._result(env, {"kind": "error", "error": "unknown_tool", "name": name}),
                self._audit("tool_call_unknown", env, name=name),
            ]
        arguments = dict(payload.get("arguments") or {})
        try:
            raw = await self._client.call(name, arguments)
        except (MCPClientError, Exception) as exc:  # noqa: BLE001 - 下游异常不得拖垮总线
            return [
                self._result(env, {"kind": "error", "error": "tool_call_failed", "name": name, "message": str(exc)}),
                self._audit("tool_call_failed", env, name=name, reason=f"{type(exc).__name__}: {exc}", level="error"),
            ]
        text = raw.get("content_text")
        if text is None:
            content = raw.get("content") or []
            text = "\n".join(
                str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text"
            )
        clipped, truncated, original_bytes = truncate_utf8(text, self.max_result_bytes)
        return [
            self._result(
                env,
                {
                    "kind": "call",
                    "name": name,
                    "result": clipped,
                    "truncated": truncated,
                    "original_bytes": original_bytes,
                    "result_bytes": len(clipped.encode("utf-8")),
                    "isError": bool(raw.get("isError", False)),
                },
            ),
            self._audit("tool.call", env, name=name, truncated=truncated, original_bytes=original_bytes),
        ]

    # -- 信封构造 -----------------------------------------------------------
    def _result(self, env: EventEnvelope, payload: dict[str, Any]) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_TOOL_RESULT,
            payload={**payload, "trace_id": env.trace_id},
            source=self.name,
            event_kind="tool.result",
            correlation_id=env.trace_id,
        )

    def _audit(self, kind: str, env: EventEnvelope, **extra: Any) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_GATEWAY_AUDIT,
            payload={"kind": kind, "plugin": self.name, "trace_id": env.trace_id, **extra},
            source="gateway",
            event_kind="gateway.audit",
            correlation_id=env.trace_id,
        )
