"""Gateway 兼容层测试：遗留总线形态（emit + InboundMessage）经网关链路可用。

覆盖三处适配：
- kernel 入站适配：publish(envelope) / emit(topic, payload) 两种总线形态都收；
- WeComChannel 入站映射：InboundMessage → dict，chat → chatid，scope 对齐遗留口径；
- AgentRunner 会话通道注入：im_factory / 进度回调 / 附件复原（ask_user_question、
  send_user_file 与企微进度气泡不因切网关而失效）。
"""

from __future__ import annotations

import asyncio
import functools
from types import SimpleNamespace

from vxbot.bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, EventBus, EventEnvelope
from vxbot.gateway import GatewayEnvelope, GatewayKernel
from vxbot.gateway.agent_runner import AgentRunner, AgentTask
from vxbot.gateway.bootstrap import build_gateway_runtime
from vxbot.gateway.channel_wecom import TOPIC_IM_MESSAGE, WeComChannel
from vxbot.gateway.jobrunner import TOPIC_OUTBOUND_NOTIFY, TOPIC_TASK_COMPLETED
from vxbot.im.base import InboundMessage, MediaRef


def asyncio_case(fn):
    """CI 未安装 pytest-asyncio 时也能运行异步用例（每次独立 event loop）。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _inbound(text: str = "你好", **kw) -> InboundMessage:
    payload = {"chat": "vex1023", "user": "vex1023", "text": text, "task": text, "msgid": "m1"}
    payload.update(kw)
    return InboundMessage(**payload)


class _Recorder:
    """按 topic 收集总线事件（emit 收到 payload、publish 收到 envelope）。"""

    def __init__(self, bus: EventBus, *topics: str):
        self.got: dict[str, list] = {t: [] for t in topics}
        for topic in topics:
            bus.on(topic, lambda env, t=topic: self.got[t].append(env))


def _wire(bus: EventBus, *, scope_prefix: str = "bot-A", im_factory=None, runner=None) -> GatewayKernel:
    """装配与生产一致的最小网关链路：WeComChannel + AgentRunner。"""
    kernel = GatewayKernel(bus, tokens={}, enforce_token=False)
    kernel.register(WeComChannel(bus, sender=None, token="", allowed_targets=(), scope_prefix=scope_prefix))
    calls: list[dict] = []

    async def fake_runner(text, cfg, *, scope, im=None, on_progress=None, attachments=None):
        calls.append({"text": text, "scope": scope, "im": im, "attachments": attachments})
        if on_progress is not None:
            on_progress({"phase": "thinking", "description": "想一下"})
        return "结果文本"

    agent = AgentRunner(bus, kernel=kernel, runner=runner or fake_runner, cfg=None, notify=True)
    agent.bind_kernel(kernel)
    if im_factory is not None:
        agent.bind_im_factory(im_factory)
    kernel.register(agent)
    return kernel, calls


@asyncio_case
async def test_legacy_emit_inbound_message_flows_through_gateway():
    """遗留企微桥的 emit(im.message, InboundMessage) 必须能走通网关全链路。"""
    bus = EventBus()
    kernel, calls = _wire(bus, im_factory=lambda msg: f"im:{msg.chat}:{msg.msgid}")
    rec = _Recorder(bus, TOPIC_TASK_COMPLETED, TOPIC_AGENT_RESULT, TOPIC_OUTBOUND_NOTIFY, TOPIC_AGENT_PROGRESS)
    await kernel.start()
    await asyncio.sleep(0)

    bus.emit(TOPIC_IM_MESSAGE, _inbound("查一下天气"))  # 遗留形态：payload 而不是信封
    await asyncio.sleep(0.1)

    # 文本抽取成功 + scope 对齐遗留口径（f"{wecom_bot_id}:{chat}"）
    assert len(calls) == 1
    assert calls[0]["text"] == "查一下天气"
    assert calls[0]["scope"] == "bot-A:vex1023"
    assert calls[0]["im"] == "im:vex1023:m1"  # 会话通道注入（问答/发文件可用）
    # 结果落 task.completed；会话内结果走遗留 agent.result 收口气泡，不再重复发一条 proactive
    assert rec.got[TOPIC_TASK_COMPLETED][0].payload["result"] == "结果文本"
    result = rec.got[TOPIC_AGENT_RESULT][0]
    assert (result.msgid, result.text) == ("m1", "结果文本")
    assert rec.got[TOPIC_OUTBOUND_NOTIFY] == []
    # 进度气泡照常刷新（遗留桥听 agent.progress，靠 msgid 关联）
    assert rec.got[TOPIC_AGENT_PROGRESS][0].msgid == "m1"
    await kernel.stop()


@asyncio_case
async def test_notify_egress_when_no_session_context():
    """无会话上下文（无 msgid / 非 im.message 来源）时，出站仍走 outbound.notify 白名单出口。"""
    bus = EventBus()
    kernel, calls = _wire(bus, im_factory=lambda msg: "im")
    await kernel.start()
    await asyncio.sleep(0)

    bus.emit(TOPIC_IM_MESSAGE, _inbound("无 msgid 的消息", msgid=""))
    await asyncio.sleep(0.1)
    assert len(calls) == 1
    await kernel.stop()


@asyncio_case
async def test_coerce_envelope_accepts_plain_envelope_and_raw_payload():
    """内核入站适配的三条路径：网关信封 / 普通信封 / 裸载荷。"""
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens={}, enforce_token=False)
    got: list[GatewayEnvelope] = []

    class Echo(WeComChannel):
        def handle(self, envelope):  # noqa: D102 - 只记录收到的信封形态
            got.append(envelope)
            return []

    channel = Echo(bus, sender=None, token="", allowed_targets=(), scope_prefix="bot-A")
    kernel.register(channel)
    await kernel.start()
    await asyncio.sleep(0)

    plain = EventEnvelope(topic=TOPIC_IM_MESSAGE, payload={"chatid": "c1", "text": "t"}, source="legacy")
    await bus.publish(plain)  # 普通 EventEnvelope → 升格为 GatewayEnvelope，字段保留
    bus.emit(TOPIC_IM_MESSAGE, {"chatid": "c2", "text": "t2"})  # 裸 dict → source=bus 兜底
    await asyncio.sleep(0.05)

    assert got[0].event_kind == TOPIC_IM_MESSAGE
    assert got[0].source == "legacy"
    assert got[0].payload == {"chatid": "c1", "text": "t"}
    assert got[0].auth == {} and got[0].meta == {}
    assert got[1].source == "bus"
    assert got[1].payload == {"chatid": "c2", "text": "t2"}
    await kernel.stop()


@asyncio_case
async def test_channel_maps_inbound_message_payload_to_chatid_and_scope():
    """InboundMessage → dict（含 chatid），scope 由前缀 + chat 拼出；非 dict 兜底 raw。"""
    ch = WeComChannel(EventBus(), sender=None, token="tok", allowed_targets=(), scope_prefix="bot-A")
    mapped = await ch.handle(GatewayEnvelope(topic=TOPIC_IM_MESSAGE, payload=_inbound(), source="wecom"))
    assert mapped[0].payload["chatid"] == "vex1023"
    assert mapped[0].payload["text"] == "你好"
    assert mapped[0].target == "vex1023"
    assert mapped[0].scope == "bot-A:vex1023"
    assert mapped[0].auth["token"] == "tok"

    # 真实企微桥口径：单聊 chat=single:<user>，出站寻址要用 userid，scope 仍按 chat 拼
    single = await ch.handle(
        GatewayEnvelope(topic=TOPIC_IM_MESSAGE, payload=_inbound(chat="single:vex1023"), source="wecom")
    )
    assert single[0].payload["chatid"] == "vex1023"
    assert single[0].target == "vex1023"
    assert single[0].scope == "bot-A:single:vex1023"

    # 群聊：chat 即群 chatid，寻址用群 chatid
    group = await ch.handle(
        GatewayEnvelope(
            topic=TOPIC_IM_MESSAGE,
            payload=_inbound(chat="grp-9", chattype="group", user="u1"),
            source="wecom",
        )
    )
    assert group[0].payload["chatid"] == "grp-9"
    assert group[0].target == "grp-9"
    assert group[0].scope == "bot-A:grp-9"

    # 非 dict / 非 pydantic 的载荷：降级进 raw，不炸
    raw = await ch.handle(GatewayEnvelope(topic=TOPIC_IM_MESSAGE, payload=object(), source="wecom"))
    assert "raw" in raw[0].payload
    assert raw[0].scope == ""


@asyncio_case
async def test_im_kwargs_degrade_when_factory_fails_or_attachments_invalid():
    """通道工厂异常 / 附件字段不合规都不得把任务打挂，只是能力降级。"""
    bus = EventBus()
    kernel, calls = _wire(bus, im_factory=lambda msg: (_ for _ in ()).throw(RuntimeError("桥没了")))
    await kernel.start()
    await asyncio.sleep(0)

    bus.emit(
        TOPIC_IM_MESSAGE,
        _inbound(attachments=[MediaRef(kind="image", path="/tmp/a.png", filename="a.png")]),
    )
    await asyncio.sleep(0.1)
    assert calls[0]["im"] is None  # 工厂抛异常 → 降级无通道
    assert [a.filename for a in calls[0]["attachments"]] == ["a.png"]  # 合规附件正常复原
    await kernel.stop()

    # 附件字段不合规（payload 里的 dict 缺必填）：不带附件，任务照跑
    agent = AgentRunner(EventBus(), kernel=None, runner=None, cfg=None)
    agent.bind_im_factory(lambda msg: "im")
    task = AgentTask(
        source=TOPIC_IM_MESSAGE,
        text="t",
        scope="s",
        target="c",
        trace_id="tr",
        attachments=[{"kind": "bogus"}],
    )
    assert agent._im_kwargs(task)["attachments"] == []


@asyncio_case
async def test_progress_cb_skips_without_msgid_and_im_kwargs_noop_without_factory():
    """无 msgid 时不发进度事件；未注入工厂时 im_kwargs 为空（老行为不变）。"""
    bus = EventBus()
    agent = AgentRunner(bus, kernel=None, runner=None, cfg=None)
    task = AgentTask(source=TOPIC_IM_MESSAGE, text="t", scope="s", target="c", trace_id="tr")
    assert agent._im_kwargs(task) == {}  # 未注入工厂：不传额外 kwargs
    assert agent._progress_cb(task) is None  # 无 msgid：不发进度

    got: list = []
    bus.on(TOPIC_AGENT_PROGRESS, lambda payload: got.append(payload))
    task2 = AgentTask(source=TOPIC_IM_MESSAGE, text="t", scope="s", target="c", trace_id="tr", msgid="m9")
    cb = agent._progress_cb(task2)
    cb({"phase": "thinking"})
    await asyncio.sleep(0.05)
    assert got and got[0].msgid == "m9"


def test_bootstrap_injects_im_factory_and_scope_prefix(tmp_path):
    """bootstrap 负责把会话通道工厂与 scope 前缀接到网关插件上（config 里放不了 callable）。"""
    cfg = SimpleNamespace(state_dir=str(tmp_path), wecom_bot_id="bot-A")
    runtime = build_gateway_runtime(cfg, EventBus(), sender="SENDER", im_factory="FACTORY")
    agent = runtime.kernel.plugins["gateway.agent_runner"].plugin
    assert agent.im_factory == "FACTORY"
    # scope 前缀与企微桥一致（f"{wecom_bot_id}:{chat}"），保证同一会话历史不断
    assert runtime.kernel.plugins["gateway.wecom"].plugin.scope_prefix == "bot-A"
    # 未注入 sender 时不注册企微渠道（无 SDK 长连接时不挂出站入口）
    no_channel = build_gateway_runtime(cfg, EventBus())
    assert "gateway.wecom" not in no_channel.plugin_names
    assert set(runtime.plugin_names) == {
        "gateway.session_ops",
        "gateway.agent_runner",
        "gateway.script_scheduler",
        "gateway.script_jobrunner",
        "gateway.wecom",
    }


@asyncio_case
async def test_same_scope_messages_run_serially_but_other_scopes_parallel():
    """同一会话串行（避免交错写会话历史/抢气泡），不同会话仍并行。"""
    bus = EventBus()
    timeline: list[tuple[str, str]] = []

    async def runner(text, cfg, *, scope, im=None, on_progress=None, attachments=None):
        timeline.append(("start", text))
        await asyncio.sleep(0.08)
        timeline.append(("end", text))
        return f"done:{text}"

    kernel, _ = _wire(bus, runner=runner)
    await kernel.start()
    await asyncio.sleep(0)

    bus.emit(TOPIC_IM_MESSAGE, _inbound("第一条", msgid="m1"))
    bus.emit(TOPIC_IM_MESSAGE, _inbound("第二条", msgid="m2"))
    await asyncio.sleep(0.02)
    bus.emit(TOPIC_IM_MESSAGE, _inbound("别的会话", chat="grp-9", chatid="grp-9", chattype="group", msgid="m3"))
    await asyncio.sleep(0.3)

    # 同 scope：第一条 end 必须在第二条 start 之前（串行）
    assert timeline.index(("end", "第一条")) < timeline.index(("start", "第二条"))
    # 不同 scope 并行：别的会话在第一条还没跑完时就已启动
    assert timeline.index(("start", "别的会话")) < timeline.index(("end", "第一条"))
    # 三条都跑完
    assert ("end", "第二条") in timeline and ("end", "别的会话") in timeline
    await kernel.stop()


@asyncio_case
async def test_enforced_token_end_to_end_legacy_inbound_still_answered():
    """生产口径（enforce_token=True + runtime token）下遗留企微入站必须被正常答复。

    回归 UAT 2026-12-29 09:07 故障：内核入站鉴权把遗留桥 emit 的无 token im.message
    一律 fail-closed 拒收，网关接管后每条用户消息都石沉大海（表现为「回答问题时卡住」）。
    """
    from vxbot.gateway import TokenSpec

    bus = EventBus()
    kernel = GatewayKernel(
        bus,
        tokens={
            "rt": TokenSpec(
                token="rt",
                allowed_targets=("vex1023",),
                allowed_ops=("im.message", "outbound.notify"),
            )
        },
        enforce_token=True,
    )
    rec = _Recorder(bus, TOPIC_AGENT_RESULT, "gateway.audit")
    sends: list[tuple[str, str]] = []

    async def sender(text, target):
        sends.append((text, target))
        return True

    kernel.register(WeComChannel(bus, sender=sender, token="rt", allowed_targets=("vex1023",), scope_prefix="bot-A"))
    calls: list[tuple[str, str]] = []

    async def fake_runner(text, cfg, *, scope, im=None, on_progress=None, attachments=None):
        calls.append((text, scope))
        return "结果文本"

    agent = AgentRunner(bus, kernel=kernel, runner=fake_runner, cfg=None, notify=True)
    agent.bind_kernel(kernel)
    agent.bind_im_factory(lambda msg: f"im:{msg.chat}:{msg.msgid}")  # 生产：wecom.bridge.channel_for
    kernel.register(agent)
    await kernel.start()
    await asyncio.sleep(0)

    bus.emit(TOPIC_IM_MESSAGE, _inbound("在吗"))  # 遗留形态（无 token）
    await asyncio.sleep(0.1)

    # 入站没被拒收：任务真的跑了、气泡也收口了、没有 auth_denied 审计
    assert calls == [("在吗", "bot-A:vex1023")]
    assert rec.got[TOPIC_AGENT_RESULT][0].text == "结果文本"
    assert not [a for a in rec.got["gateway.audit"] if a.payload.get("kind") == "auth_denied"]
    assert sends == []  # 会话内结果走气泡收口，不再重复发 proactive
    await kernel.stop()
