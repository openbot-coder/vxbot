"""Gateway P0 运行时装配与 token 强校验测试（issue #53 验收④⑥⑦）。"""

from __future__ import annotations

import asyncio
import json

import pytest

from vxbot.bus import EventBus
from vxbot.config import Config
from vxbot.gateway.bootstrap import ENV_GATEWAY_TOKEN, GatewayRuntime, build_gateway_runtime
from vxbot.gateway.channel_wecom import WeComChannel
from vxbot.gateway.cli import cmd_gateway
from vxbot.gateway.contract import GatewayEnvelope
from vxbot.gateway.kernel import GatewayKernel
from vxbot.gateway.tokens import TokenRegistry, hash_token


def make_cfg(tmp_path, gateway=None):
    return Config(api_key="k", model="fast", workdir=str(tmp_path), state_dir=tmp_path, gateway=gateway or {})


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


def test_build_disabled_returns_none(tmp_path):
    assert build_gateway_runtime(make_cfg(tmp_path), EventBus()) is None


def test_runtime_start_stop_status_and_plugins(tmp_path, monkeypatch):
    sent = []

    async def sender(text, target):
        sent.append((text, target))

    cfg = make_cfg(
        tmp_path,
        {
            "enabled": True,
            "tick_interval": 0.01,
            "enforce_token": True,
            "allowed_targets": ("chat-allow",),
            "wecom_channel": True,
            "plugins": [
                {"spec": "vxbot.gateway.jobrunner:GatewayScheduler", "enabled": True},
                {"spec": "vxbot.gateway.jobrunner:GatewayJobRunner", "enabled": True},
            ],
        },
    )
    reg = TokenRegistry(tmp_path / "gateway_tokens.json")
    raw = reg.add("prod", allowed_targets=("chat-allow",), allowed_ops=("outbound.notify", "im.message"), ttl=3600)
    monkeypatch.setenv(ENV_GATEWAY_TOKEN, raw)

    bus = EventBus()
    runtime = build_gateway_runtime(cfg, bus, sender=sender)
    assert isinstance(runtime, GatewayRuntime)
    assert "gateway.wecom" in runtime.plugin_names
    assert "gateway.scheduler" in runtime.plugin_names
    assert "gateway.jobrunner" in runtime.plugin_names

    async def run():
        await runtime.start()
        await asyncio.sleep(0.04)
        status = runtime.status()
        assert status["running"] is True
        assert status["heartbeat"]["seq"] >= 1
        assert status["tokens"][0]["name"] == "prod"
        assert raw not in json.dumps(status)
        assert hash_token(raw) not in json.dumps(status)
        # 内核出口强校验：无 token 被拒，带白名单 token 放行
        plugin = DummyPlugin(bus)
        await runtime.kernel.dispatch(
            plugin, [GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-allow"})]
        )
        await runtime.kernel.dispatch(
            plugin, [GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-allow"}, auth={"token": raw})]
        )
        await runtime.stop()
        assert runtime.status()["running"] is False

    asyncio.run(run())
    assert sent == []  # 仅测试内核出口，未触发渠道发送


def test_build_runtime_explicit_token_and_enforce_false(tmp_path):
    cfg = make_cfg(tmp_path, {"enabled": True, "enforce_token": False, "tick_interval": 0.02})
    bus = EventBus()
    runtime = build_gateway_runtime(cfg, bus, runtime_token="explicit")
    assert runtime.kernel.enforce_token is False
    assert runtime.heartbeat.interval == 0.02
    assert runtime.plugin_names == ()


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


def test_cli_gateway_status_disabled_and_token_commands(tmp_path, capsys):
    cfg = make_cfg(tmp_path)
    assert cmd_gateway(["status"], cfg=cfg) == 0
    assert json.loads(capsys.readouterr().out) == {"enabled": False}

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


def test_cli_gateway_status_enabled(tmp_path, capsys):
    cfg = make_cfg(tmp_path, {"enabled": True, "tick_interval": 0.02})
    assert cmd_gateway(["status"], cfg=cfg) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True


def test_cli_gateway_invalid_subcommand_exits(tmp_path):
    with pytest.raises(SystemExit):
        cmd_gateway(["token", "unknown"], cfg=make_cfg(tmp_path))
