"""Gateway P1（AgentRunner + SessionOps，issue #53）契约与验收测试。"""

from __future__ import annotations

import asyncio
import functools
import json
from types import SimpleNamespace

import pytest

from vxbot.bus import EventBus
from vxbot.gateway import GatewayEnvelope, GatewayKernel, TokenSpec
from vxbot.gateway.agent_runner import TOPIC_AGENT_REQUEST, AgentRunner, _default_planner, _default_runner
from vxbot.gateway.bootstrap import build_gateway_runtime
from vxbot.gateway.channel_wecom import TOPIC_IM_MESSAGE, WeComChannel
from vxbot.gateway.jobrunner import (
    TOPIC_GATEWAY_AUDIT,
    TOPIC_OUTBOUND_NOTIFY,
    TOPIC_SCHEDULE_FIRED,
    TOPIC_TASK_COMPLETED,
    TOPIC_TASK_ERROR,
)
from vxbot.gateway.session_ops import (
    TOPIC_SESSION_COMPACT,
    TOPIC_SESSION_QUEUE,
    TOPIC_SESSION_RESULT,
    TOPIC_SESSION_STEER,
    SessionOps,
    SessionStore,
)

RT_TOKEN = "rt-test-token"
SPEC = TokenSpec(
    token=RT_TOKEN,
    allowed_targets=("chat-1", "scheduler:job-1", "s-1", "s1"),
    allowed_ops=(
        TOPIC_IM_MESSAGE,
        TOPIC_OUTBOUND_NOTIFY,
        TOPIC_AGENT_REQUEST,
        TOPIC_SESSION_STEER,
        TOPIC_SESSION_QUEUE,
        TOPIC_SESSION_COMPACT,
    ),
)


def _env(topic: str, payload, *, source: str = "", scope: str = "", **kw) -> GatewayEnvelope:
    return GatewayEnvelope(topic=topic, payload=payload, source=source, scope=scope, **kw)


def _auth() -> dict:
    return {"token": RT_TOKEN}


def asyncio_case(fn):
    """CI 未安装 pytest-asyncio 时也能运行异步用例（每次独立 event loop）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


class Collector:
    """按 topic 收集总线事件（供端到端断言）。"""

    def __init__(self, bus: EventBus):
        self.got: dict[str, list[GatewayEnvelope]] = {}
        for topic in (
            TOPIC_TASK_COMPLETED,
            TOPIC_TASK_ERROR,
            TOPIC_OUTBOUND_NOTIFY,
            TOPIC_SESSION_RESULT,
            TOPIC_GATEWAY_AUDIT,
            TOPIC_AGENT_REQUEST,
        ):
            bus.on(topic, lambda env, t=topic: self.got.setdefault(t, []).append(env))

    def of(self, topic: str) -> list[GatewayEnvelope]:
        return self.got.get(topic, [])


# -- SessionOps ------------------------------------------------------------


def test_session_store_isolation():
    store = SessionStore()
    assert store.pop_task("a") is None
    assert store.enqueue("a", "task-a") == 1
    assert store.enqueue("b", {"task": "task-b"}) == 1
    assert store.pop_task("a") == "task-a"
    assert store.pop_task("a") is None
    assert store.add_steer("a", "s1") == 1
    assert store.pop_steers("a") == ["s1"]
    assert store.pop_steers("a") == []
    assert store.request_compact("a") is True
    assert store.request_compact("a") is False
    assert store.consume_compact("a") is True
    assert store.consume_compact("a") is False
    assert store.state("a") is store.state("a")


def test_session_ops_capabilities():
    bus = EventBus()
    ops = SessionOps(bus)
    steer = ops.handle(_env(TOPIC_SESSION_STEER, {"text": " 慢一点 "}, scope="s1", correlation_id="t1"))
    assert steer[0].topic == TOPIC_SESSION_RESULT
    assert steer[0].payload["status"] == "steered"
    assert steer[0].payload["depth"] == 1
    assert ops.store.pop_steers("s1") == ["慢一点"]

    queue = ops.handle(_env(TOPIC_SESSION_QUEUE, {"task": {"task": "q1"}}, correlation_id="t2", scope="s1"))
    assert queue[0].payload["status"] == "queued"
    assert ops.store.pop_task("s1") == {"task": "q1"}

    compact = ops.handle(_env(TOPIC_SESSION_COMPACT, {}, correlation_id="t3", scope="s1"))
    assert compact[0].payload["status"] == "compacted"
    assert compact[0].payload["requested"] is True
    assert ops.store.consume_compact("s1") is True

    # scope 从 payload 派生，文本从 prompt/content/非字符串派生
    for scope_key, text_key, text in (
        ("scope", "prompt", "p"),
        ("session_id", "content", 123),
        ("target", "text", ""),
    ):
        out = ops.handle(_env(TOPIC_SESSION_STEER, {scope_key: "s2", text_key: text}, correlation_id="t4"))
        assert out[0].payload["scope"] == "s2"
    assert list(ops.store.pop_steers("s2")) == ["p", "123", ""]


def test_session_ops_missing_scope_and_non_dict():
    ops = EventBus()
    store = SessionOps(ops)
    out = store.handle(_env(TOPIC_SESSION_STEER, "plain", correlation_id="t0"))
    assert out[0].topic == TOPIC_GATEWAY_AUDIT
    assert out[0].payload["kind"] == "session_scope_missing"


@pytest.mark.parametrize(
    "auth,scope,op",
    [
        ({}, "chat-1", TOPIC_SESSION_STEER),
        ({"token": "unknown"}, "chat-1", TOPIC_SESSION_STEER),
        (_auth(), "other-chat", TOPIC_SESSION_QUEUE),
        (_auth(), "chat-1", "session.unknown"),
    ],
)
def test_session_ops_auth_denied(auth, scope, op):
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    ops = SessionOps(bus)
    ops.bind_kernel(kernel)
    kernel.register(ops)
    out = ops.handle(_env(op, {"text": "x"}, scope=scope, auth=auth, correlation_id="t1"))
    assert out[0].topic == TOPIC_GATEWAY_AUDIT
    assert out[0].payload["kind"] == "auth_denied"
    assert list(ops.store.state(scope).steers) == []
    assert list(ops.store.state(scope).queue) == []


def test_session_ops_auth_ok_with_kernel():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    ops = SessionOps(bus)
    ops.bind_kernel(kernel)
    kernel.register(ops)
    out = ops.handle(_env(TOPIC_SESSION_STEER, {"text": "ok"}, scope="chat-1", auth=_auth(), correlation_id="t1"))
    assert out[0].topic == TOPIC_SESSION_RESULT
    assert ops.store.pop_steers("chat-1") == ["ok"]


# -- AgentRunner：三源 + token + 能力联动 -----------------------------------


@asyncio_case
@pytest.mark.parametrize(
    "envelope,expected_text,expected_scope",
    [
        (
            _env(
                TOPIC_IM_MESSAGE,
                {"text": "你好", "chatid": "chat-1"},
                source="wecom",
                meta={"gateway": "wecom"},
                auth=_auth(),
            ),
            "你好",
            "chat-1",
        ),
        (
            _env(
                TOPIC_SCHEDULE_FIRED,
                {"mode": "prompt", "prompt": "早报", "job_id": "job-1", "target": "scheduler:job-1"},
                source="gateway.scheduler",
            ),
            "早报",
            "scheduler:job-1",
        ),
        (
            _env(TOPIC_AGENT_REQUEST, {"task": "查数据", "scope": "s-1"}, auth=_auth()),
            "查数据",
            "s-1",
        ),
    ],
)
async def test_three_sources_to_task_completed(envelope, expected_text, expected_scope):
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    seen: list[str] = []

    async def runner(text, cfg, *, scope):
        seen.append(text)
        return f"done:{text}@{scope}"

    agent = AgentRunner(bus, kernel=kernel, runner=runner, runtime_token=RT_TOKEN)
    kernel.register(agent)
    await kernel.start()
    collector = Collector(bus)
    await bus.publish(envelope)
    await bus.drain()

    assert seen == [expected_text]
    completed = collector.of(TOPIC_TASK_COMPLETED)
    assert len(completed) == 1
    assert completed[0].payload["result"] == f"done:{expected_text}@{expected_scope}"
    assert completed[0].payload["scope"] == expected_scope
    assert completed[0].payload["source"] == envelope.topic
    assert collector.of(TOPIC_GATEWAY_AUDIT) == []


@asyncio_case
async def test_im_message_notify_and_allow_notify_false():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    agent = AgentRunner(bus, kernel=kernel, runner=lambda t, c, *, scope: asyncio.sleep(0, result="ok"))
    kernel.register(agent)
    await kernel.start()
    collector = Collector(bus)
    await bus.publish(
        _env(
            TOPIC_IM_MESSAGE,
            {"text": "hi", "chatid": "chat-1"},
            source="wecom",
            meta={"gateway": "wecom"},
            auth=_auth(),
        )
    )
    await bus.drain()
    assert len(collector.of(TOPIC_OUTBOUND_NOTIFY)) == 1
    assert collector.of(TOPIC_OUTBOUND_NOTIFY)[0].payload["target"] == "chat-1"
    assert collector.of(TOPIC_OUTBOUND_NOTIFY)[0].auth == _auth()

    silent = AgentRunner(
        EventBus(),
        runner=lambda t, c, *, scope: asyncio.sleep(0, result="ok"),
        notify=False,
    )
    out = await silent.handle(
        _env(TOPIC_IM_MESSAGE, {"text": "hi", "chatid": "chat-1"}, meta={"gateway": "wecom"}, auth=_auth())
    )
    assert [e.topic for e in out] == [TOPIC_TASK_COMPLETED]


@asyncio_case
async def test_agent_runner_ignores_and_guards():
    async def runner(text, cfg, *, scope):
        return "ok"

    agent = AgentRunner(EventBus(), runner=runner)
    cases = [
        _env(TOPIC_IM_MESSAGE, {"text": "raw", "chatid": "chat-1"}),  # 未映射
        _env(TOPIC_IM_MESSAGE, {"chatid": "chat-1"}, meta={"gateway": "wecom"}),  # 空文本
        _env(TOPIC_SCHEDULE_FIRED, {"kind": "job", "task": "登记制作业", "schedule": {"kind": "job"}}),
        _env(TOPIC_SCHEDULE_FIRED, {"mode": "prompt", "schedule": {}}),
        _env(TOPIC_AGENT_REQUEST, {}),  # 空文本
    ]
    for env in cases:
        out = await agent.handle(env)
        assert out[0].topic == TOPIC_GATEWAY_AUDIT
        assert out[0].payload["kind"] in {"event_ignored", "task_text_missing"}

    no_target = await agent.handle(_env(TOPIC_IM_MESSAGE, {"text": "x"}, meta={"gateway": "wecom"}))
    assert [e.topic for e in no_target] == [TOPIC_TASK_COMPLETED]

    loop_out = await agent.handle(_env(TOPIC_AGENT_REQUEST, {"task": "x", "gateway_hop": "loop"}))
    assert loop_out[0].payload["kind"] == "recursion_denied"
    self_out = await agent.handle(_env(TOPIC_AGENT_REQUEST, {"task": "x"}, source=agent.name))
    assert self_out[0].payload["kind"] == "recursion_denied"


@asyncio_case
@pytest.mark.parametrize(
    "topic,payload,auth",
    [
        (TOPIC_IM_MESSAGE, {"text": "hi", "chatid": "other"}, _auth()),
        (TOPIC_IM_MESSAGE, {"text": "hi", "chatid": "chat-1"}, {}),
        (TOPIC_IM_MESSAGE, {"text": "hi", "chatid": "chat-1"}, {"token": "bad"}),
        (TOPIC_AGENT_REQUEST, {"task": "hi", "scope": "s1"}, {}),
    ],
)
async def test_agent_runner_auth_denied(topic, payload, auth):
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    called: list[str] = []

    async def runner(text, cfg, *, scope):
        called.append(text)
        return "ok"

    agent = AgentRunner(bus, kernel=kernel, runner=runner, runtime_token=RT_TOKEN)
    kernel.register(agent)
    await kernel.start()
    collector = Collector(bus)
    env = _env(topic, payload, auth=auth, correlation_id="t-auth")
    if topic == TOPIC_IM_MESSAGE:
        env.meta = {"gateway": "wecom"}
    await bus.publish(env)
    await bus.drain()
    assert called == []
    assert collector.of(TOPIC_TASK_COMPLETED) == []
    assert len(collector.of(TOPIC_GATEWAY_AUDIT)) == 1
    assert collector.of(TOPIC_GATEWAY_AUDIT)[0].payload["kind"] == "auth_denied"


@asyncio_case
async def test_agent_runner_error_to_task_error():
    async def runner(text, cfg, *, scope):
        raise RuntimeError("llm down")

    agent = AgentRunner(EventBus(), runner=runner)
    out = await agent.handle(_env(TOPIC_AGENT_REQUEST, {"task": "hi", "scope": "s1"}, correlation_id="t-err"))
    assert [e.topic for e in out] == [TOPIC_TASK_ERROR, TOPIC_GATEWAY_AUDIT]
    assert out[0].payload["error"] == "RuntimeError: llm down"
    assert out[1].payload["kind"] == "agent_error"


@asyncio_case
async def test_session_ops_and_agent_runner_integration():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    ops = SessionOps(bus)
    ops.bind_kernel(kernel)
    kernel.register(ops)
    seen: list[str] = []

    async def runner(text, cfg, *, scope):
        seen.append(text)
        return f"ran:{text}"

    agent = AgentRunner(bus, kernel=kernel, runner=runner, session_ops=ops, runtime_token=RT_TOKEN)
    kernel.register(agent)
    await kernel.start()
    collector = Collector(bus)

    for topic, payload in (
        (TOPIC_SESSION_STEER, {"text": "用中文", "scope": "chat-1"}),
        (TOPIC_SESSION_COMPACT, {"scope": "chat-1"}),
        (TOPIC_SESSION_QUEUE, {"task": "排队任务", "scope": "chat-1"}),
    ):
        await bus.publish(_env(topic, payload, scope="chat-1", auth=_auth(), correlation_id="t-cap"))
    await bus.drain()
    assert len(collector.of(TOPIC_SESSION_RESULT)) == 3
    assert seen == []

    # 队列中的任务被下一次同 scope 会话消费，steer 与 compact 一并生效
    await bus.publish(_env(TOPIC_AGENT_REQUEST, {"scope": "chat-1"}, auth=_auth(), correlation_id="t-consume"))
    await bus.drain()
    assert seen == ["用中文\n排队任务"]
    assert collector.of(TOPIC_TASK_COMPLETED)[0].payload["steers"] == ["用中文"]
    assert collector.of(TOPIC_TASK_COMPLETED)[0].payload["compact"] is True

    # schedule.fired steer 模式：无排队任务时合并 steer 文本
    await bus.publish(
        _env(
            TOPIC_SCHEDULE_FIRED,
            {"mode": "steer", "prompt": "追加指令", "job_id": "job-1", "target": "scheduler:job-1"},
            source="gateway.scheduler",
        )
    )
    await bus.drain()
    assert seen[-1] == "追加指令"
    assert collector.of(TOPIC_TASK_COMPLETED)[-1].payload["steers"] == ["追加指令"]

    await bus.publish(
        _env(
            TOPIC_SESSION_QUEUE,
            {"task": {"task": "dict排队"}, "scope": "chat-1"},
            scope="chat-1",
            auth=_auth(),
            correlation_id="t-dictq",
        )
    )
    await bus.drain()
    await bus.publish(_env(TOPIC_AGENT_REQUEST, {"scope": "chat-1"}, auth=_auth(), correlation_id="t-dictconsume"))
    await bus.drain()
    assert seen[-1] == "dict排队"

    # 无 SessionOps 时不消费会话状态
    solo = AgentRunner(EventBus(), runner=runner)
    out = await solo.handle(_env(TOPIC_AGENT_REQUEST, {"task": "solo", "scope": "s1"}))
    assert out[0].payload["result"] == "ran:solo"


# -- LLM 并发委托 + 汇总 ----------------------------------------------------


@asyncio_case
async def test_orchestrate_concurrent_delegation_and_summary():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    collector = Collector(bus)
    barrier = asyncio.Event()
    arrived: list[str] = []
    lock = asyncio.Lock()

    async def runner(text, cfg, *, scope):
        if text.startswith("子:"):
            async with lock:
                arrived.append(text)
            if len(arrived) == 2:
                barrier.set()
            await asyncio.wait_for(barrier.wait(), timeout=3)  # 串行执行必然超时 → 证明真并发
            return f"结果({text})"
        return text

    async def planner(text):
        return ["子:A", "子:B"]

    agent = AgentRunner(bus, kernel=kernel, runner=runner, planner=planner)
    kernel.register(agent)
    await kernel.start()
    await bus.publish(
        _env(
            TOPIC_AGENT_REQUEST,
            {"task": "总任务", "scope": "chat-1", "target": "chat-1", "orchestrate": True},
            auth=_auth(),
            correlation_id="t-orch",
        )
    )
    await bus.drain()
    assert sorted(arrived) == ["子:A", "子:B"]
    subs = [e for e in collector.of(TOPIC_TASK_COMPLETED) if e.payload.get("subtask_id")]
    assert len(subs) == 2
    summaries = [e for e in collector.of(TOPIC_TASK_COMPLETED) if e.payload.get("kind") == "summary"]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.payload["delegated_count"] == 2
    assert "结果(子:A)" in summary.payload["result"]
    assert "结果(子:B)" in summary.payload["result"]
    assert {r["subtask_id"] for r in summary.payload["results"]} == {"t-orch:0", "t-orch:1"}
    assert len(collector.of(TOPIC_OUTBOUND_NOTIFY)) == 1


@asyncio_case
@pytest.mark.parametrize("mode", ["json", "bad_json", "raise", "empty", "explicit_single"])
async def test_orchestrate_planner_fallbacks(mode):
    async def runner(text, cfg, *, scope):
        if mode == "json" and text.startswith("把下面任务"):
            return json.dumps(["甲", "乙"], ensure_ascii=False)
        if mode == "bad_json" and text.startswith("把下面任务"):
            return "非 JSON 输出"
        if mode == "raise" and text.startswith("把下面任务"):
            raise ValueError("plan error")
        if mode == "empty" and text.startswith("把下面任务"):
            return "[]"
        return f"ok:{text}"

    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    agent = AgentRunner(bus, kernel=kernel, runner=runner, runtime_token=RT_TOKEN)
    kernel.register(agent)
    await kernel.start()
    collector = Collector(bus)
    payload = {"task": "总任务", "scope": "s1", "orchestrate": True}
    if mode == "explicit_single":
        payload["subtasks"] = ["唯一子任务"]
    await bus.publish(_env(TOPIC_AGENT_REQUEST, payload, auth=_auth(), correlation_id="t-fb"))
    await bus.drain()
    summaries = [e for e in collector.of(TOPIC_TASK_COMPLETED) if e.payload.get("kind") == "summary"]
    if mode == "json":
        assert len(summaries) == 1
        assert summaries[0].payload["delegated_count"] == 2
    else:
        assert summaries == []
        completed = collector.of(TOPIC_TASK_COMPLETED)
        assert len(completed) == 1
        assert completed[0].payload["result"] == "ok:总任务"


def test_effective_auth_fallback():
    agent = AgentRunner(EventBus())
    assert agent._effective_auth(SimpleNamespace(auth={})) == {}
    agent.kernel = SimpleNamespace(runtime_token="from-kernel")
    assert agent._effective_auth(SimpleNamespace(auth={})) == {"token": "from-kernel"}
    agent.kernel = SimpleNamespace(
        runtime_token="",
        plugins={"w": SimpleNamespace(plugin=SimpleNamespace(runtime_token="from-wecom"))},
    )
    assert agent._effective_auth(SimpleNamespace(auth={})) == {"token": "from-wecom"}
    assert agent._effective_auth(SimpleNamespace(auth=_auth())) == _auth()


def test_bootstrap_p1_binding():
    cfg = SimpleNamespace(
        state_dir="/tmp/vxbot-p1-state",
        gateway={
            "enabled": True,
            "enforce_token": True,
            "wecom_channel": True,
            "plugins": [
                {"spec": "vxbot.gateway.session_ops:SessionOps", "enabled": True},
                {"spec": "vxbot.gateway.agent_runner:AgentRunner", "enabled": True},
            ],
        },
    )
    runtime = build_gateway_runtime(cfg, EventBus(), runtime_token=RT_TOKEN)
    assert runtime is not None
    plugins = {name: rec.plugin for name, rec in runtime.kernel.plugins.items()}
    assert isinstance(plugins["gateway.session_ops"], SessionOps)
    assert isinstance(plugins["gateway.agent_runner"], AgentRunner)
    assert isinstance(plugins["gateway.wecom"], WeComChannel)
    assert plugins["gateway.session_ops"].kernel is runtime.kernel
    assert plugins["gateway.agent_runner"].kernel is runtime.kernel
    assert plugins["gateway.agent_runner"].session_ops is plugins["gateway.session_ops"]
    assert plugins["gateway.agent_runner"].cfg is cfg


@asyncio_case
async def test_default_runner_and_planner_json_error(monkeypatch):
    calls: list[tuple[str, str, str]] = []

    async def fake_run_agent(text, cfg, on_progress=None, attachments=None, *, im=None, scope=None):
        calls.append((text, type(cfg).__name__, scope))
        assert (on_progress, attachments, im) == (None, None, None)
        return "default-runner-ok"

    monkeypatch.setattr("vxbot.agent.core.run_agent", fake_run_agent)
    cfg = SimpleNamespace(name="cfg")
    assert await _default_runner("hi", cfg, scope="s1") == "default-runner-ok"
    assert calls == [("hi", "SimpleNamespace", "s1")]

    async def bad(text, cfg, *, scope):
        return "[not-valid-json]"

    assert await _default_planner("总任务", bad, None, "s1") == ["总任务"]


@asyncio_case
async def test_orchestrate_timeout_falls_back_to_collected_results():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={RT_TOKEN: SPEC}, enforce_token=True)
    collector = Collector(bus)

    async def runner(text, cfg, *, scope):
        if text.startswith("子:"):
            raise RuntimeError("sub failed")
        return f"ok:{text}"

    async def planner(text):
        return ["子:甲", "子:乙"]

    agent = AgentRunner(
        bus,
        kernel=kernel,
        runner=runner,
        planner=planner,
        runtime_token=RT_TOKEN,
        delegate_timeout=0.01,
    )
    kernel.register(agent)
    await kernel.start()
    # 子委托均失败，仅产出 task.error → 等待超时后按空结果汇总
    await bus.publish(
        _env(
            TOPIC_AGENT_REQUEST,
            {"task": "总任务", "scope": "s1", "target": "s1", "orchestrate": True},
            auth=_auth(),
            correlation_id="t-timeout",
        )
    )
    await bus.drain()
    assert len(collector.of(TOPIC_TASK_ERROR)) == 2
    summaries = [e for e in collector.of(TOPIC_TASK_COMPLETED) if e.payload.get("kind") == "summary"]
    assert len(summaries) == 1
    assert summaries[0].payload["delegated_count"] == 0
