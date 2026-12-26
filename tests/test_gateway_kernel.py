"""GatewayKernel 契约与内核测试（issue #53 P0 地基）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from vxbot.bus import EventBus, EventEnvelope
from vxbot.gateway import (
    TOPIC_GATEWAY_AUDIT,
    TOPIC_PLUGIN_FAILED,
    TOPIC_PLUGIN_STARTED,
    GatewayConfigError,
    GatewayEnvelope,
    GatewayKernel,
    GatewayPlugin,
    TokenSpec,
)


class StubSource(GatewayPlugin):
    """eventsource 桩：可配置出站信封与失败模式。"""

    name = "stub_source"
    role = "eventsource"
    listen = ("im.message",)
    allowed_publish = ("outbound",)

    def __init__(self, bus: EventBus, *, fail_start: bool = False, fail_stop: bool = False):
        super().__init__(bus)
        self.received: list[EventEnvelope] = []
        self.outbox: list[GatewayEnvelope] = []
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.started = False
        self.stopped = False

    def handle(self, envelope: EventEnvelope) -> list[GatewayEnvelope]:
        self.received.append(envelope)
        return self.outbox

    async def start(self) -> None:
        if self.fail_start:
            raise RuntimeError("stub start failure")
        self.started = True

    async def stop(self) -> None:
        if self.fail_stop:
            raise RuntimeError("stub stop failure")
        self.stopped = True


class StubTransducer(GatewayPlugin):
    """transducer 桩：async handle、返回 None、可抛异常。"""

    name = "stub_transducer"
    role = "transducer"
    listen = ("outbound",)

    def __init__(self, bus: EventBus, *, mode: str = "ok"):
        super().__init__(bus)
        self.mode = mode
        self.received: list[EventEnvelope] = []
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def handle(self, envelope: EventEnvelope):
        if self.mode == "raise":
            raise ValueError("boom")
        self.received.append(envelope)
        if self.mode == "none":
            return None
        return []


def make_env(topic: str = "im.message", **kwargs) -> GatewayEnvelope:
    return GatewayEnvelope(topic=topic, payload="p", **kwargs)


def collect(bus: EventBus, topic: str) -> list:
    seen: list = []
    bus.on(topic, seen.append)
    return seen


# ---------------------------------------------------------------------------
# GatewayEnvelope
# ---------------------------------------------------------------------------
class TestGatewayEnvelope:
    def test_defaults_and_trace_mapping(self):
        env = GatewayEnvelope(topic="im.message", payload=1)
        assert env.event_kind == "" and env.auth == {} and env.meta == {}
        assert env.trace_id == env.correlation_id
        assert env.event_source == env.source == ""
        env.trace_id = "t-123"
        env.event_source = "wecom"
        assert env.correlation_id == "t-123" and env.source == "wecom"

    def test_publishable_via_bus_and_recorded(self):
        """扩展信封可走既有 publish 并按事实层落库（形态与 EventEnvelope 兼容）。"""
        bus = EventBus()
        seen: list = []
        bus.register_store(SimpleNamespace(record=seen.append))
        done: list = []
        bus.on("im.message", done.append)
        asyncio.run(bus.publish(make_env(event_kind="im.message", source="wecom")))
        assert len(done) == 1 and len(seen) == 1
        assert done[0].event_kind == "im.message"


# ---------------------------------------------------------------------------
# TokenSpec
# ---------------------------------------------------------------------------
class TestTokenSpec:
    def test_validate_passes(self):
        spec = TokenSpec(token="k", allowed_targets=("wecom:u1",), allowed_ops=("publish",))
        assert spec.validate(target="wecom:u1", op="publish") is None

    def test_expired(self):
        spec = TokenSpec(token="k", expires_at=100.0)
        assert "过期" in (spec.validate(now=200.0) or "")

    def test_target_denied(self):
        spec = TokenSpec(token="k", allowed_targets=("wecom:u1",))
        assert "不允许目标" in (spec.validate(target="wecom:u2") or "")

    def test_op_denied(self):
        spec = TokenSpec(token="k", allowed_ops=("publish",))
        assert "不允许操作" in (spec.validate(op="steer") or "")


# ---------------------------------------------------------------------------
# GatewayPlugin 契约
# ---------------------------------------------------------------------------
class TestGatewayPluginContract:
    def test_priority_explicit_overrides_role_default(self):
        p = StubSource.__new__(StubSource)
        p.priority = 5
        p.role = "transducer"
        assert p.effective_priority() == 5

    def test_priority_defaults_by_role(self):
        assert StubSource.__new__(StubSource).effective_priority() == 10
        assert StubTransducer.__new__(StubTransducer).effective_priority() == 100

    def test_base_handle_returns_empty_list(self):
        base = GatewayPlugin.__new__(GatewayPlugin)
        assert base.handle(make_env()) == []


# ---------------------------------------------------------------------------
# GatewayKernel 加载（fail-closed）
# ---------------------------------------------------------------------------
class TestKernelLoad:
    def test_load_ok_with_options_and_skip_disabled(self):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        loaded = kernel.load_from_config(
            [
                {"spec": "tests.test_gateway_kernel:StubSource", "enabled": True},
                {"spec": "tests.test_gateway_kernel:StubTransducer", "enabled": False},
            ]
        )
        assert [p.name for p in loaded] == ["stub_source"]
        assert bus._plugins == {}  # 内核登记不进 bus._plugins（订阅由内核接管）

    def test_bad_spec_format_rejects(self):
        kernel = GatewayKernel(EventBus())
        with pytest.raises(GatewayConfigError, match="spec 格式错误"):
            kernel.load_from_config([{"spec": "no-colon"}])

    def test_import_failure_rejects(self):
        kernel = GatewayKernel(EventBus())
        with pytest.raises(GatewayConfigError, match="导入失败"):
            kernel.load_from_config([{"spec": "no_such_module_xyz:Nope"}])

    def test_not_gateway_plugin_rejects(self):
        kernel = GatewayKernel(EventBus())
        with pytest.raises(GatewayConfigError, match="契约不符"):
            kernel.load_from_config([{"spec": "tests.test_gateway_kernel:Plain"}])

    def test_missing_name_rejects(self):
        kernel = GatewayKernel(EventBus())
        with pytest.raises(GatewayConfigError, match="缺少 name"):
            kernel.validate_plugin(GatewayPlugin.__new__(GatewayPlugin), spec="x:Y")

    def test_invalid_role_rejects(self):
        kernel = GatewayKernel(EventBus())
        plugin = StubSource.__new__(StubSource)
        plugin.name = "bad"
        plugin.role = "weird"
        with pytest.raises(GatewayConfigError, match="role 非法"):
            kernel.validate_plugin(plugin)

    def test_duplicate_name_rejects(self):
        kernel = GatewayKernel(EventBus())
        kernel.load_from_config([{"spec": "tests.test_gateway_kernel:StubSource"}])
        with pytest.raises(GatewayConfigError, match="重名"):
            kernel.validate_plugin(StubSource(kernel.bus))


class Plain:  # 非 gateway 插件
    def __init__(self, bus, **kwargs):
        self.bus = bus


# ---------------------------------------------------------------------------
# 启动排序与健康聚合
# ---------------------------------------------------------------------------
class TestKernelStart:
    def test_start_orders_by_priority_and_records_health(self):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config(
            [
                {"spec": "tests.test_gateway_kernel:StubTransducer"},  # priority 100
                {"spec": "tests.test_gateway_kernel:StubSource"},  # priority 10
            ]
        )
        started_events = collect(bus, TOPIC_PLUGIN_STARTED)
        asyncio.run(kernel.start())
        assert all(p.plugin.started for p in kernel.plugins.values())
        # 启动顺序以 started 事件为准：priority 10 的 eventsource 先于 100 的 transducer
        assert [e.payload["name"] for e in started_events] == ["stub_source", "stub_transducer"]

    def test_start_failure_isolated_and_recorded(self):
        """单插件启动失败不阻断其它插件；failed 事件落库。"""
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config([{"spec": "tests.test_gateway_kernel:StubSource", "options": {"fail_start": True}}])
        failed_events = collect(bus, TOPIC_PLUGIN_FAILED)
        asyncio.run(kernel.start())
        assert kernel.plugins["stub_source"].health == "failed"
        assert len(failed_events) == 1 and "stub start failure" in failed_events[0].payload["error"]

    def test_stop_reverses_and_unsubscribes(self):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config([{"spec": "tests.test_gateway_kernel:StubSource"}])
        asyncio.run(kernel.start())
        asyncio.run(kernel.stop())
        assert kernel.plugins["stub_source"].plugin.stopped is True
        # off 之后消息不再投递给插件
        asyncio.run(bus.publish(make_env()))
        src = kernel.plugins["stub_source"].plugin
        assert src.received == []

    def test_stop_failure_does_not_break_others(self):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config(
            [
                {"spec": "tests.test_gateway_kernel:StubSource", "options": {"fail_stop": True}},
                {"spec": "tests.test_gateway_kernel:StubTransducer"},
            ]
        )
        asyncio.run(kernel.start())
        asyncio.run(kernel.stop())  # stub_source 停止失败但 transducer 已停止
        assert kernel.plugins["stub_transducer"].plugin.stopped is True


# ---------------------------------------------------------------------------
# 出口白名单（决策 5）
# ---------------------------------------------------------------------------
class TestDispatchWhitelist:
    def _ready_kernel(self, outbox: list[GatewayEnvelope]) -> tuple[GatewayKernel, StubSource, EventBus]:
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config([{"spec": "tests.test_gateway_kernel:StubSource"}])
        src = kernel.plugins["stub_source"].plugin
        src.outbox = outbox
        return kernel, src, bus

    def test_allowed_topic_reaches_downstream(self):
        env = make_env(topic="outbound", target="wecom:u1")
        kernel, _, bus = self._ready_kernel([env])
        seen = collect(bus, "outbound")
        asyncio.run(kernel.start())
        asyncio.run(bus.publish(make_env(topic="im.message")))
        assert len(seen) == 1 and seen[0].target == "wecom:u1"

    def test_denied_topic_blocked_and_audited(self):
        env = make_env(topic="session.result")  # 未在 allowed_publish
        kernel, _, bus = self._ready_kernel([env])
        audit = collect(bus, TOPIC_GATEWAY_AUDIT)
        seen = collect(bus, "session.result")
        asyncio.run(kernel.start())
        asyncio.run(bus.publish(make_env(topic="im.message")))
        assert seen == []  # 越权信封未发布
        assert len(audit) == 1
        body = audit[0].payload
        assert body["kind"] == "publish_denied" and body["plugin"] == "stub_source"
        assert body["topic"] == "session.result" and body["trace_id"] == env.trace_id

    def test_listener_ignores_none_and_exceptions(self):
        bus = EventBus()
        kernel = GatewayKernel(bus)
        kernel.load_from_config(
            [
                {"spec": "tests.test_gateway_kernel:StubTransducer", "options": {"mode": "none"}},
            ]
        )
        asyncio.run(kernel.start())
        asyncio.run(bus.publish(make_env(topic="outbound")))  # 返回 None 不报错
        kernel.plugins["stub_transducer"].plugin.mode = "raise"
        asyncio.run(bus.publish(make_env(topic="outbound")))  # handle 抛异常被吞


# ---------------------------------------------------------------------------
# token 校验（决策 10，fail-closed）
# ---------------------------------------------------------------------------
class TestAuthorize:
    def _kernel(self, tokens=None) -> GatewayKernel:
        return GatewayKernel(EventBus(), tokens=tokens or {})

    def test_missing_token_denied(self):
        with pytest.raises(PermissionError, match="缺少 token"):
            self._kernel().authorize(make_env(auth={}))

    def test_unknown_token_denied(self):
        with pytest.raises(PermissionError, match="未知 token"):
            self._kernel(tokens={"k": TokenSpec(token="k")}).authorize(make_env(auth={"token": "other"}))

    def test_expired_denied(self):
        kernel = self._kernel(tokens={"k": TokenSpec(token="k", expires_at=1.0)})
        with pytest.raises(PermissionError, match="过期"):
            kernel.authorize(make_env(auth={"token": "k"}), target="", op="")

    def test_target_and_op_enforced(self):
        kernel = self._kernel(
            tokens={"k": TokenSpec(token="k", allowed_targets=("wecom:u1",), allowed_ops=("publish",))}
        )
        with pytest.raises(PermissionError, match="不允许目标"):
            kernel.authorize(make_env(auth={"token": "k"}), target="wecom:u2", op="publish")
        with pytest.raises(PermissionError, match="不允许操作"):
            kernel.authorize(make_env(auth={"token": "k"}), target="wecom:u1", op="steer")

    def test_valid_token_passes(self):
        kernel = self._kernel(
            tokens={"k": TokenSpec(token="k", allowed_targets=("wecom:u1",), allowed_ops=("publish",))}
        )
        kernel.authorize(make_env(auth={"token": "k"}), target="wecom:u1", op="publish")  # 不抛即通过

    def test_empty_registry_denies_everything(self):
        with pytest.raises(PermissionError, match="未知 token"):
            self._kernel().authorize(make_env(auth={"token": "k"}))


# ---------------------------------------------------------------------------
# status 巡检
# ---------------------------------------------------------------------------
class TestStatus:
    def test_status_view(self):
        bus = EventBus()
        kernel = GatewayKernel(bus, tokens={"k": TokenSpec(token="k")}, enforce_token=True)
        kernel.load_from_config([{"spec": "tests.test_gateway_kernel:StubSource"}])
        view = kernel.status()
        assert view["token_count"] == 1 and view["enforce_token"] is True
        st = view["plugins"]["stub_source"]
        assert st["role"] == "eventsource" and st["priority"] == 10
        assert st["health"] == "loaded" and st["listen"] == ["im.message"]
        assert st["allowed_publish"] == ["outbound"]
