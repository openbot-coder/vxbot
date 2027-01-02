"""Gateway P0 运行时装配与 token 强校验测试（issue #53 验收④⑥⑦）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from vxbot.bus import EventBus
from vxbot.config import Config
from vxbot.gateway.bootstrap import (
    ENV_GATEWAY_TOKEN,
    TICK_INTERVAL,
    TOKEN_FILE,
    GatewayRuntime,
    build_gateway_runtime,
)
from vxbot.gateway.channel_wecom import WeComChannel
from vxbot.gateway.cli import cmd_gateway
from vxbot.gateway.contract import GatewayEnvelope
from vxbot.gateway.kernel import GatewayKernel
from vxbot.gateway.tokens import TokenRegistry, hash_token


def make_cfg(tmp_path):
    return Config(api_key="sk-test", model="fast", workdir=str(tmp_path), state_dir=tmp_path)


class DummyPlugin:
    name = "dummy"
    role = "sink"
    allowed_subscribe = ()
    allowed_publish = ("outbound.notify",)

    def __init__(self, bus):
        self.bus = bus

    async def start(self):
        return None

    async def stop(self):
        return None

    async def handle(self, envelope):
        return []


def test_build_runtime_always_enabled(tmp_path):
    """issue #67：gateway 无开关，调用即返回运行时；内核固定装配含脚本调度插件。"""
    runtime = build_gateway_runtime(make_cfg(tmp_path), EventBus())
    assert isinstance(runtime, GatewayRuntime)
    assert runtime.plugin_names == (
        "gateway.session_ops",
        "gateway.agent_runner",
        "gateway.script_scheduler",
        "gateway.script_jobrunner",
    )
    assert runtime.heartbeat.interval == TICK_INTERVAL
    assert runtime.kernel.enforce_token is True


def test_runtime_start_stop_status_and_wecom_channel(tmp_path, monkeypatch):
    sent = []

    async def sender(text, target):
        sent.append((text, target))

    cfg = make_cfg(tmp_path)
    reg = TokenRegistry(tmp_path / TOKEN_FILE)
    raw = reg.add("prod", allowed_targets=("chat-allow",), allowed_ops=("outbound.notify", "im.message"), ttl=3600)
    monkeypatch.setenv(ENV_GATEWAY_TOKEN, raw)

    bus = EventBus()
    runtime = build_gateway_runtime(cfg, bus, sender=sender)
    assert isinstance(runtime, GatewayRuntime)
    assert "gateway.wecom" in runtime.plugin_names

    async def run():
        await runtime.start()
        await asyncio.sleep(0.02)
        status = runtime.status()
        assert status["running"] is True
        assert status["tokens"][0]["name"] == "prod"
        assert raw not in json.dumps(status)
        assert hash_token(raw) not in json.dumps(status)
        # 内核出口强校验：无鉴权被拒，带白名单鉴权放行
        plugin = DummyPlugin(bus)
        await runtime.kernel.dispatch(
            plugin, [GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-allow"})]
        )
        await runtime.kernel.dispatch(
            plugin,
            [GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-allow"}, auth={"token": raw})],
        )
        await runtime.stop()
        assert runtime.status()["running"] is False

    asyncio.run(run())
    assert sent == []  # 仅测试内核出口，未触发渠道发送


def test_wecom_channel_loop_guard_and_target_whitelist():
    async def sender(text, target):
        raise AssertionError("不应发送")

    bus = EventBus()
    ch = WeComChannel(bus, sender=sender, token="tok", allowed_targets=("chat-ok",))
    loop = GatewayEnvelope(topic="im.message", payload={"chatid": "chat-ok"}, meta={"gateway": "wecom"})
    assert asyncio.run(ch.handle(loop)) == []

    denied = asyncio.run(
        ch.handle(GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-bad", "text": "hi"}))
    )
    assert denied[0].payload["ok"] is False
    assert "白名单" in denied[0].payload["detail"]

    sent = []

    async def ok_sender(text, target):
        sent.append((text, target))

    ch2 = WeComChannel(bus, sender=ok_sender, token="tok", allowed_targets=("chat-ok",))
    mapped = asyncio.run(ch2.handle(GatewayEnvelope(topic="im.message", payload={"chatid": "chat-ok"})))
    assert mapped[0].meta["gateway"] == "wecom"
    assert mapped[0].auth["token"] == "tok"
    out = asyncio.run(ch2.handle(GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-ok", "text": "hi"})))
    assert sent == [("hi", "chat-ok")]
    assert any(e.topic == "gateway.audit" and e.payload["ok"] is True for e in out)


def test_kernel_enforce_token_denied_emits_audit():
    bus = EventBus()
    kernel = GatewayKernel(bus, tokens=[], enforce_token=True)
    plugin = DummyPlugin(bus)
    asyncio.run(kernel.dispatch(plugin, [GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-1"})]))
    # 审计事件已发出（不抛异常，fail-closed）
    assert kernel.enforce_token is True


def test_cli_gateway_status_and_token_commands(tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    assert cmd_gateway(["status"], cfg=cfg) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True

    assert (
        cmd_gateway(
            ["token", "add", "ops", "--targets", "chat-1, chat-2", "--ops", "outbound.notify", "--ttl", "60"], cfg=cfg
        )
        == 0
    )
    out = capsys.readouterr().out
    first = json.loads(out.splitlines()[0])
    raw = first["token"]
    assert raw and first["name"] == "ops"
    assert "仅此一次" in out.splitlines()[1]
    # 文件只存摘要
    assert raw not in (tmp_path / "gateway_tokens.json").read_text(encoding="utf-8")

    assert cmd_gateway(["token", "list"], cfg=cfg) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and listed[0]["allowed_targets"] == ["chat-1", "chat-2"]
    assert "token" not in listed[0]

    assert cmd_gateway(["token", "revoke", "ops"], cfg=cfg) == 0
    assert json.loads(capsys.readouterr().out) == {"name": "ops", "revoked": True}
    assert cmd_gateway(["token", "revoke", "ops"], cfg=cfg) == 0
    assert json.loads(capsys.readouterr().out) == {"name": "ops", "revoked": False}


def test_cli_gateway_invalid_subcommand_exits(tmp_path):
    with pytest.raises(SystemExit):
        cmd_gateway(["token", "unknown"], cfg=make_cfg(tmp_path))


def _wecom_inbound(text: str = "在吗"):
    from vxbot.im.base import InboundMessage

    return InboundMessage(chat="vex1023", user="vex1023", text=text, task=text, msgid="m1")


def test_wecom_channel_inbound_token_follows_runtime_token(tmp_path, monkeypatch):
    """issue #72：企微渠道入站信封带运行时 token，能过出口鉴权并触发 agent_runner。

    rc5（issue #67 精简重构）曾把 WeComChannel 的 token 硬编码成 ""，导致每条企微入站
    `im.message` 信封缺 token，被 kernel.dispatch 出口 fail-closed 拒掉（agent_runner
    只收到 auth_denied / event_ignored 审计，用户消息无响应）。
    """
    from vxbot.gateway.channel_wecom import TOPIC_IM_MESSAGE
    from vxbot.gateway.jobrunner import TOPIC_GATEWAY_AUDIT

    raw = TokenRegistry(tmp_path / TOKEN_FILE).add(
        "runtime", allowed_targets=("vex1023",), allowed_ops=("im.message", "outbound.notify"), ttl=3600
    )
    monkeypatch.setenv(ENV_GATEWAY_TOKEN, raw)
    sent: list[tuple[str, str]] = []

    async def sender(text, target):
        sent.append((text, target))
        return True

    bus = EventBus()
    runtime = build_gateway_runtime(make_cfg(tmp_path), bus, sender=sender)
    channel = runtime.kernel.plugins["gateway.wecom"].plugin
    agent = runtime.kernel.plugins["gateway.agent_runner"].plugin
    assert channel.token == raw  # 渠道 token 与 agent.runtime_token 同源（VXBOT_GATEWAY_TOKEN）
    assert agent.runtime_token == raw

    calls: list[tuple[str, str]] = []

    async def fake_runner(text, cfg, *, scope, im=None, on_progress=None, attachments=None):
        calls.append((text, scope))
        return "完整回答"

    agent.runner = fake_runner
    audits: list[dict] = []
    bus.on(TOPIC_GATEWAY_AUDIT, lambda env: audits.append(env.payload))

    async def run():
        await runtime.start()
        await asyncio.sleep(0)
        bus.emit(TOPIC_IM_MESSAGE, _wecom_inbound("在吗"))  # 遗留形态（总线 payload 无 token）
        await asyncio.sleep(0.1)
        await runtime.stop()

    asyncio.run(run())
    assert calls == [("在吗", calls[0][1])] and calls[0][1].endswith(":vex1023")  # 任务真的跑了
    assert not [a for a in audits if a.get("kind") == "auth_denied"]  # 出口没有再拒收
    assert sent == [("完整回答", "vex1023")]  # 结果经 outbound.notify 回到会话


def test_wecom_channel_without_runtime_token_still_fail_closed(tmp_path, monkeypatch):
    """issue #72 反向用例：未配置 VXBOT_GATEWAY_TOKEN 时维持 fail-closed，inbound 仍被拒。"""
    from vxbot.gateway.channel_wecom import TOPIC_IM_MESSAGE
    from vxbot.gateway.jobrunner import TOPIC_GATEWAY_AUDIT

    TokenRegistry(tmp_path / TOKEN_FILE).add(
        "runtime", allowed_targets=("vex1023",), allowed_ops=("im.message", "outbound.notify"), ttl=3600
    )
    monkeypatch.delenv(ENV_GATEWAY_TOKEN, raising=False)
    bus = EventBus()
    runtime = build_gateway_runtime(make_cfg(tmp_path), bus, sender=lambda text, target: True)
    agent = runtime.kernel.plugins["gateway.agent_runner"].plugin
    assert runtime.kernel.plugins["gateway.wecom"].plugin.token == ""
    assert agent.runtime_token == ""

    calls: list[str] = []

    async def fake_runner(text, cfg, **kw):
        calls.append(text)
        return "不应被调用"

    agent.runner = fake_runner
    audits: list[dict] = []
    bus.on(TOPIC_GATEWAY_AUDIT, lambda env: audits.append(env.payload))

    async def run():
        await runtime.start()
        await asyncio.sleep(0)
        bus.emit(TOPIC_IM_MESSAGE, _wecom_inbound("在吗"))
        await asyncio.sleep(0.1)
        await runtime.stop()

    asyncio.run(run())
    assert calls == []  # 没 token 就不许进 agent_runner
    assert any(a.get("kind") == "auth_denied" and "缺少 token" in str(a.get("reason")) for a in audits)
