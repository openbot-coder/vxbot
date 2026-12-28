"""Gateway P2：McpGateway（tool.search/describe/call + 32KB 截断 + 工具名冲突拒启）。"""

from __future__ import annotations

import asyncio
import functools
import json
import sys

import pytest

from vxbot.bus import EventBus
from vxbot.gateway.contract import TOPIC_GATEWAY_AUDIT, GatewayEnvelope
from vxbot.gateway.kernel import ENFORCED_TOPICS, GatewayConfigError, GatewayKernel
from vxbot.gateway.mcpgateway import (
    DEFAULT_MAX_RESULT_BYTES,
    NAME,
    TOPIC_TOOL_CALL,
    TOPIC_TOOL_DESCRIBE,
    TOPIC_TOOL_RESULT,
    TOPIC_TOOL_SEARCH,
    MCPClientError,
    McpGateway,
    MCPStdioClient,
    ToolConflictError,
    ToolInfo,
    truncate_utf8,
)
from vxbot.gateway.tokens import TokenSpec


def asyncio_case(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class Collector:
    def __init__(self):
        self.items = []

    def __call__(self, env):
        self.items.append(env)


class FakeMCPClient:
    def __init__(self, tools=None, result=None, error=None, fail_start=False, stop_called=None):
        self._tools = (
            tools
            if tools is not None
            else [
                {"name": "github_get_repo", "description": "Get GitHub repo", "inputSchema": {"type": "object"}},
                {"name": "github_list_issues", "description": "List GitHub issues", "inputSchema": {"type": "object"}},
            ]
        )
        self._result = result if result is not None else {"content_text": "ok", "isError": False}
        self._error = error
        self._fail_start = fail_start
        self.stop_called = stop_called
        self.calls = []

    async def start(self):
        if self._fail_start:
            raise MCPClientError("start failed")
        return [ToolInfo(**t) for t in self._tools]

    async def call(self, name, arguments=None):
        self.calls.append((name, arguments))
        if self._error is not None:
            raise self._error
        return self._result

    async def stop(self):
        if self.stop_called is not None:
            self.stop_called.append("stopped")


class LegacyClient:
    """仅提供 tools() 的注入客户端（无 start）。"""

    def __init__(self, tools=None):
        self._tools = tools or [ToolInfo(name="github_ping", description="ping")]

    async def tools(self):
        return self._tools


def _env(topic, payload=None, *, source="test", trace_id="t-p2", **extra):
    return GatewayEnvelope(
        topic=topic,
        payload=payload or {},
        source=source,
        correlation_id=trace_id,
        **extra,
    )


async def _collect(gw, env):
    out = await gw.handle(env)
    assert all(isinstance(e, GatewayEnvelope) for e in out)
    assert all(e.topic in gw.allowed_publish for e in out)
    return [e.payload for e in out]


def _kernel(bus, enforce=False):
    return GatewayKernel(
        bus,
        tokens={"ch1": TokenSpec(token="rt-1")},
        enforce_token=enforce,
    )


# -- 内核工具命名空间 -------------------------------------------------------
def test_enforced_topics_include_tool_trio():
    assert {TOPIC_TOOL_SEARCH, TOPIC_TOOL_DESCRIBE, TOPIC_TOOL_CALL} <= ENFORCED_TOPICS


@asyncio_case
async def test_kernel_tool_registry_and_conflict():
    bus = EventBus()
    kernel = _kernel(bus)
    kernel.register_tool("github_get_repo", owner="mcp")
    kernel.register_tool("github_get_repo", owner="mcp")  # 同 owner 幂等
    kernel.register_tools(["github_list_issues", "read_file"], owner="mcp")
    assert kernel.is_tool_conflict("github_get_repo", "mcp") is False
    assert kernel.is_tool_conflict("github_get_repo", "other") is True
    assert kernel.is_tool_conflict("unknown_tool", "other") is False
    assert kernel.status()["tools"]["github_get_repo"] == "mcp"
    with pytest.raises(GatewayConfigError, match="工具名冲突"):
        kernel.register_tool("github_get_repo", owner="other")
    with pytest.raises(GatewayConfigError, match="工具名冲突"):
        kernel.register_tools(["ok_new", "github_get_repo"], owner="other")
    assert "ok_new" not in kernel.tools  # 整批拒绝，保持原子性
    with pytest.raises(GatewayConfigError, match="工具名不能为空"):
        kernel.register_tool("  ", owner="mcp")
    with pytest.raises(GatewayConfigError, match="工具名不能为空"):
        kernel.register_tools(["valid", ""], owner="mcp")


# -- 契约与启停 -------------------------------------------------------------
@asyncio_case
async def test_mcp_contract_and_noop_when_unconfigured():
    bus = EventBus()
    kernel = _kernel(bus)
    gw = McpGateway(bus)
    gw.bind_kernel(kernel)
    assert gw.name == NAME
    assert gw.listen == (TOPIC_TOOL_SEARCH, TOPIC_TOOL_DESCRIBE, TOPIC_TOOL_CALL)
    assert gw.allowed_publish == (TOPIC_TOOL_RESULT, TOPIC_GATEWAY_AUDIT)
    await gw.start()
    assert gw.client is None
    assert "read_file" in kernel.tools
    assert await gw.handle(_env("im.message")) == []
    assert await _collect(gw, _env(TOPIC_TOOL_CALL, {"name": "github_get_repo"})) == [
        {"kind": "error", "error": "unknown_tool", "name": "github_get_repo", "trace_id": "t-p2"},
        {"kind": "tool_call_unknown", "plugin": NAME, "trace_id": "t-p2", "name": "github_get_repo"},
    ]
    await gw.stop()


@asyncio_case
async def test_mcp_start_registers_tools_and_stop_cleans():
    bus = EventBus()
    kernel = _kernel(bus)
    stopped = []
    client = FakeMCPClient(stop_called=stopped)
    gw = McpGateway(bus, client=client)
    gw.bind_kernel(kernel)
    kernel.register(gw)
    await kernel.start()
    assert kernel.plugins[NAME].health == "started"
    assert gw.client is client
    assert kernel.tools["github_get_repo"] == NAME
    assert set(gw._tools) == {"github_get_repo", "github_list_issues"}
    await gw.stop()
    assert stopped == ["stopped"]
    assert gw._tools == {}


@asyncio_case
async def test_mcp_legacy_client_without_start():
    bus = EventBus()
    gw = McpGateway(bus, client=LegacyClient())
    await gw.start()
    assert "github_ping" in gw._tools
    await gw.stop()


@asyncio_case
async def test_mcp_tool_conflict_rejects_start():
    bus = EventBus()
    kernel = _kernel(bus)
    gw = McpGateway(bus, client=FakeMCPClient(tools=[{"name": "read_file", "description": "conflict"}]))
    gw.bind_kernel(kernel)
    kernel.register(gw)
    bus.on(TOPIC_GATEWAY_AUDIT, Collector())
    bus.on("gateway.plugin.failed", Collector())
    with pytest.raises(ToolConflictError, match="工具名冲突"):
        await gw.start()
    assert "read_file" not in gw._tools
    # 内核 start 捕获异常 → health=failed + 事件落库
    await kernel.start()
    assert kernel.plugins[NAME].health == "failed"


@asyncio_case
async def test_mcp_client_error_propagates_and_stops_stdio():
    bus = EventBus()
    gw = McpGateway(bus, command=["/bin/true"])
    with pytest.raises(MCPClientError):
        await gw.start()  # 非 JSON-RPC 输出 → EOF → MCPClientError
    assert gw.client is None


@asyncio_case
async def test_mcp_start_failure_cleans_injected_client():
    bus = EventBus()
    stopped = []
    gw = McpGateway(bus, client=FakeMCPClient(fail_start=True, stop_called=stopped))
    with pytest.raises(MCPClientError, match="start failed"):
        await gw.start()
    assert stopped == ["stopped"]


# -- tool.search / describe / call ------------------------------------------
@asyncio_case
async def test_tool_search_and_describe():
    bus = EventBus()
    gw = McpGateway(bus, client=FakeMCPClient(), max_result_bytes=DEFAULT_MAX_RESULT_BYTES)
    await gw.start()
    out = await _collect(gw, _env(TOPIC_TOOL_SEARCH, {"query": "ISSUES", "limit": 1}))
    assert out[0]["kind"] == "search"
    assert out[0]["count"] == 1
    assert out[0]["tools"] == [{"name": "github_list_issues", "description": "List GitHub issues"}]
    assert out[1]["kind"] == "tool.search"
    out = await _collect(gw, _env(TOPIC_TOOL_SEARCH, {}))
    assert out[0]["count"] == 2
    out = await _collect(gw, _env(TOPIC_TOOL_DESCRIBE, {"name": "github_get_repo"}))
    assert out[0]["kind"] == "describe"
    assert out[0]["inputSchema"] == {"type": "object"}
    assert out[1]["kind"] == "tool.describe"
    out = await _collect(gw, _env(TOPIC_TOOL_DESCRIBE, {"name": "no_such_tool"}))
    assert out[0]["kind"] == "error" and out[0]["error"] == "unknown_tool"
    assert out[1]["kind"] == "tool_describe_unknown"
    await gw.stop()


@asyncio_case
async def test_tool_call_ok_and_32kb_truncation():
    bus = EventBus()
    client = FakeMCPClient(result={"content_text": "中" * 20000, "isError": False})
    gw = McpGateway(bus, client=client, max_result_bytes=32 * 1024)
    await gw.start()
    out = await _collect(gw, _env(TOPIC_TOOL_CALL, {"name": "github_get_repo", "arguments": {"owner": "vxquant"}}))
    assert client.calls == [("github_get_repo", {"owner": "vxquant"})]
    result, audit = out
    assert result["kind"] == "call" and result["name"] == "github_get_repo"
    assert result["truncated"] is True
    assert result["original_bytes"] == 60000
    assert result["result_bytes"] <= 32 * 1024
    assert result["trace_id"] == audit["trace_id"] == "t-p2"
    assert audit["kind"] == "tool.call" and audit["original_bytes"] == 60000
    # 未截断边界 + content 列表形态
    client._result = {"content": [{"type": "text", "text": "short"}, {"type": "image", "data": "x"}]}
    out = await _collect(gw, _env(TOPIC_TOOL_CALL, {"name": "github_list_issues"}))
    assert out[0]["result"] == "short"
    assert out[0]["truncated"] is False and out[0]["original_bytes"] == 5
    assert out[0]["isError"] is False
    await gw.stop()


@asyncio_case
async def test_truncate_utf8_exact_boundary():
    assert truncate_utf8("abc", 32 * 1024) == ("abc", False, 3)
    text, clipped, size = truncate_utf8("中" * 100, 10)
    assert clipped is True and size == 300 and text == "中中中"  # 9 字节，不产生半个汉字


@asyncio_case
async def test_tool_call_errors_and_conflict_guard():
    bus = EventBus()
    kernel = _kernel(bus)
    client = FakeMCPClient(error=MCPClientError("upstream 500"))
    gw = McpGateway(bus, client=client)
    gw.bind_kernel(kernel)
    await gw.start()
    out = await _collect(gw, _env(TOPIC_TOOL_CALL, {"name": "github_get_repo"}))
    assert out[0]["error"] == "tool_call_failed"
    assert "upstream 500" in out[0]["message"]
    assert out[1]["kind"] == "tool_call_failed" and out[1]["level"] == "error"
    # 运行时工具名冲突防绕过（MCP 已注册的工具被其他 owner 抢占）
    kernel.tools["github_get_repo"] = "another"
    out = await _collect(gw, _env(TOPIC_TOOL_CALL, {"name": "github_get_repo"}))
    assert out[0]["error"] == "tool_conflict"
    assert out[1]["kind"] == "tool_conflict_denied"
    await gw.stop()


@asyncio_case
async def test_mcp_auth_denied_fail_closed():
    bus = EventBus()
    kernel = _kernel(bus, enforce=True)
    gw = McpGateway(bus, client=FakeMCPClient())
    gw.bind_kernel(kernel)
    await gw.start()
    for env in [
        _env(TOPIC_TOOL_CALL, {"name": "github_get_repo"}, source="unknown"),
        _env(TOPIC_TOOL_SEARCH, {}, source="unknown"),
        _env(
            TOPIC_TOOL_DESCRIBE, {"name": "github_get_repo"}, source="unknown", auth={"channel": "ch1", "token": "bad"}
        ),
    ]:
        out = await _collect(gw, env)
        assert out[0]["kind"] == "auth_denied"
    assert gw.client.calls == []  # 未执行任何工具调用
    await gw.stop()


# -- 真实 MCP stdio JSON-RPC 2.0 帧协议 ------------------------------------
STDIO_SERVER = r"""
import json, sys

TOOLS = [
    {"name": "github_get_repo", "description": "Get a GitHub repo", "inputSchema": {"type": "object"}},
    {"name": "read_file", "description": "conflict", "inputSchema": {"type": "object"}},
]

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05"}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        name = msg.get("params", {}).get("name")
        if name == "fail_me":
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "boom"}})
        else:
            send({"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "repo=" + str(name)}]}})
    # notifications/initialized 无 id，不回复
send({"jsonrpc": "2.0", "method": "notifications/exit"})
"""


def _stdio_command():
    return [sys.executable, "-c", STDIO_SERVER]


@asyncio_case
async def test_mcp_stdio_client_real_subprocess():
    client = MCPStdioClient(_stdio_command(), timeout=10.0)
    tools = await client.start()
    assert [t.name for t in tools] == ["github_get_repo", "read_file"]
    res = await client.call("github_get_repo", {"owner": "vxquant"})
    assert res["content"][0]["text"] == "repo=github_get_repo"
    with pytest.raises(MCPClientError, match="MCP 错误"):
        await client.call("fail_me")
    await client.stop()
    await client.stop()  # 幂等


@asyncio_case
async def test_mcp_stdio_client_error_paths():
    with pytest.raises(MCPClientError, match="command 不能为空"):
        await MCPStdioClient([]).start()
    bad = MCPStdioClient(["/nonexistent-mcp-binary-xyz"])
    with pytest.raises(MCPClientError, match="进程启动失败"):
        await bad.start()
    # 写前未启动 / 进程已终止
    client = MCPStdioClient(_stdio_command())
    with pytest.raises(MCPClientError, match="进程未启动"):
        await client._write({"jsonrpc": "2.0"})
    # 请求超时
    slow = MCPStdioClient([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3)
    with pytest.raises(MCPClientError, match="请求超时"):
        await slow.start()
    await slow.stop()
    # 帧解析容错与 pending 清理
    client = MCPStdioClient(_stdio_command())
    client._pending[99] = asyncio.get_running_loop().create_future()
    await client.stop()
    assert client._pending == {}


@asyncio_case
async def test_mcp_stdio_frame_tolerance_and_write_failure():
    client = MCPStdioClient(_stdio_command())
    await client.stop()
    client._proc = None
    await client._read_loop()  # proc 为空直接返回

    class _Lines:
        def __init__(self, lines):
            self.lines = list(lines)

        async def readline(self):
            if self.lines:
                return self.lines.pop(0)
            raise RuntimeError("stream broken")

    class _BrokenStdin:
        def write(self, _data):
            raise BrokenPipeError("pipe closed")

        async def drain(self):
            return None

    class _Proc:
        def __init__(self, stdout):
            self.stdout = stdout
            self.stdin = _BrokenStdin()
            self.returncode = None

        def terminate(self):
            self.returncode = -15

        async def wait(self):
            return -15

    fut = asyncio.get_running_loop().create_future()
    client._proc = _Proc(_Lines([b"not-json\n", b"[1, 2]\n"]))
    client._pending[7] = fut
    await client._read_loop()
    assert fut.done() and isinstance(fut.exception(), MCPClientError)
    assert client._pending == {}
    with pytest.raises(MCPClientError, match="写入失败"):
        await client._write({"jsonrpc": "2.0"})


@asyncio_case
async def test_mcp_stop_kill_fallback():
    class _StubbornProc:
        returncode = None

        def __init__(self, gone=False):
            self.gone = gone

        def terminate(self):
            return None

        def kill(self):
            if self.gone:
                raise ProcessLookupError("already gone")

        async def wait(self):
            if not getattr(self, "waited", False):
                self.waited = True
                raise asyncio.TimeoutError
            return 0

    for gone in (False, True):
        client = MCPStdioClient(_stdio_command())
        client._proc = _StubbornProc(gone=gone)
        await client.stop()
        assert client._proc is None


@asyncio_case
async def test_mcp_stdio_large_frame_above_default_limit():
    # 默认 asyncio 64KB readline 上限会截断大工具结果；8MB limit 保证 32KB 截断前完整接收
    script = (
        "import json,sys\n"
        "for line in sys.stdin:\n"
        "    m=json.loads(line); rid=m.get('id')\n"
        "    if rid is None: continue\n"
        "    if m['method']=='initialize': r={'protocolVersion':'2024-11-05'}\n"
        "    elif m['method']=='tools/list': r={'tools':[{'name':'big','description':'big'}]}\n"
        "    else: r={'content':[{'type':'text','text':'中'*40000}]}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':rid,'result':r},ensure_ascii=False)+'\\n'); sys.stdout.flush()\n"
    )
    client = MCPStdioClient([sys.executable, "-c", script], timeout=10.0)
    assert [t.name for t in await client.start()] == ["big"]
    res = await client.call("big")
    assert len(res["content"][0]["text"]) == 40000
    await client.stop()


@asyncio_case
async def test_tool_result_and_audit_persist_for_trace(tmp_path):
    from vxbot.bus.events import EventStore

    bus = EventBus()
    store = EventStore(tmp_path / "events.db")
    bus.register_store(store)
    await store.start()
    kernel = GatewayKernel(bus)
    gw = McpGateway(bus, client=FakeMCPClient())
    gw.bind_kernel(kernel)
    kernel.register(gw)
    await kernel.start()
    await bus.publish(_env(TOPIC_TOOL_CALL, {"name": "github_get_repo"}, trace_id="trace-persist"))
    for _ in range(50):
        if len(store.query(topic=TOPIC_TOOL_RESULT, correlation_id="trace-persist")) >= 1:
            break
        await asyncio.sleep(0.05)
    await kernel.stop()
    await store.stop()
    results = store.query(topic=TOPIC_TOOL_RESULT, correlation_id="trace-persist")
    audits = store.query(topic=TOPIC_GATEWAY_AUDIT, correlation_id="trace-persist")
    assert len(results) == 1 and json.loads(results[0]["payload_json"])["trace_id"] == "trace-persist"
    assert any(json.loads(a["payload_json"])["kind"] == "tool.call" for a in audits)
