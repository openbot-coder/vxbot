"""阶段2+3 补充覆盖：唯一形态（gateway + codemode）接线、遗留配置字段忽略、NATS 边界。"""

from __future__ import annotations

import asyncio
import types

from vxbot.bus import EventBus
from vxbot.bus.backends.nats import NATSBackend
from vxbot.config import config_from_config_json


def test_config_ignores_legacy_mode_fields(tmp_path):
    """存量 config.json 的 gateway 段 / tool_mode / plugins 一律忽略：不报错、不映射。"""
    data = {
        "provider": {"api_key": "k", "model": "m"},
        "wecom": {"bot_id": "b", "secret": "s", "allow_from": "*"},
        "agent": {
            "tool_mode": "native",
            "plugins": [{"spec": "vxbot.im.telegram:TelegramPlugin", "enabled": True}],
            "event_backend": "nats",
            "nats_url": "nats://x:4222",
        },
        "gateway": {"enabled": False, "wecom_channel": True, "plugins": [{"spec": "a:B"}]},
    }
    cfg = config_from_config_json(data, tmp_path)
    assert cfg.event_backend == "nats" and cfg.nats_url == "nats://x:4222"
    for field in ("tool_mode", "plugins", "gateway"):
        assert not hasattr(cfg, field)


def _wecom_cfg(tmp_path, bot_id="bot", secret="sss"):
    return types.SimpleNamespace(
        wecom_bot_id=bot_id,
        wecom_secret=secret,
        wecom_ws_url="wss://x",
        wecom_heartbeat=30,
        wecom_reconnect_delay=5,
        state_dir=tmp_path,
        workdir=str(tmp_path),
        wecom_bot_name="vxbot",
        wecom_allow_from="*",
        wecom_max_concurrency=2,
        wecom_task_timeout=0,
    )


def test_build_plugins_wires_gateway_only(tmp_path):
    from vxbot.cli import build_plugins

    bus = EventBus()
    build_plugins(_wecom_cfg(tmp_path), bus)
    # 遗留总线插件（task_runner / wecom 插件）已物理删除，只剩出站 dispatcher 与 scheduler
    assert set(bus._plugins) == {"outbound_dispatcher"}
    assert getattr(bus, "schedule_registry", None) is not None
    assert bus.wecom_bridge is not None
    runtime = bus.gateway
    assert {
        "gateway.session_ops",
        "gateway.agent_runner",
        "gateway.script_scheduler",
        "gateway.script_jobrunner",
        "gateway.wecom",
    } <= set(runtime.plugin_names)


def test_build_plugins_without_wecom_credentials(tmp_path):
    from vxbot.cli import build_plugins

    bus = EventBus()
    build_plugins(_wecom_cfg(tmp_path, bot_id="", secret=""), bus)
    assert getattr(bus, "wecom_bridge", None) is None
    # 无企微凭据：仍装配 gateway 内核，只是不注册企微渠道（sender 为空）
    assert "gateway.wecom" not in set(bus.gateway.plugin_names)
    assert "gateway.agent_runner" in set(bus.gateway.plugin_names)


def test_nats_connect_with_injected_client():
    class Fake:
        async def publish(self, *a):
            pass

        async def subscribe(self, *a, **kw):
            pass

        async def drain(self):
            pass

    backend = NATSBackend(client=Fake())
    asyncio.run(backend.connect())  # 已有 client，不再 import nats
    assert backend._client is not None


def test_nats_subscribe_without_client():
    backend = NATSBackend()
    backend.subscribe("x", lambda e: None)
    asyncio.run(backend.drain())  # client 为 None 直接返回
