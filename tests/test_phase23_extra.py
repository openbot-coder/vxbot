"""阶段2+3 补充覆盖：build_plugins 动态接线、配置解析、NATS 边界、wiki 并发写。"""

from __future__ import annotations

import asyncio
import json
import types

from vxbot.bus import EventBus
from vxbot.bus.backends.nats import NATSBackend
from vxbot.config import _parse_plugins_env, config_from_config_json


def test_parse_plugins_env():
    assert _parse_plugins_env("") == []
    data = [{"spec": "a:B", "enabled": True}, "not-dict", 123]
    assert _parse_plugins_env(json.dumps(data)) == [{"spec": "a:B", "enabled": True}]
    assert _parse_plugins_env("not json") == []
    assert _parse_plugins_env('{"a":1}') == []


def test_config_from_json_plugins(tmp_path):
    data = {
        "provider": {"api_key": "k", "model": "m"},
        "wecom": {"bot_id": "b", "secret": "s", "allow_from": "*"},
        "agent": {
            "plugins": [{"spec": "vxbot.im.telegram:TelegramPlugin", "enabled": False}],
            "event_backend": "nats",
            "nats_url": "nats://x:4222",
        },
    }
    cfg = config_from_config_json(data, tmp_path)
    assert cfg.event_backend == "nats" and cfg.nats_url == "nats://x:4222"
    assert cfg.plugins[0]["enabled"] is False


def test_build_plugins_registers_core_and_optional(tmp_path):
    from vxbot.cli import build_plugins

    cfg = types.SimpleNamespace(
        wecom_bot_id="bot",
        wecom_secret="sec",
        wecom_ws_url="wss://x",
        wecom_heartbeat=30,
        wecom_reconnect_delay=5,
        state_dir=tmp_path,
        workdir=str(tmp_path),
        wecom_bot_name="vxbot",
        wecom_allow_from="*",
        wecom_max_concurrency=2,
        wecom_task_timeout=0,
        plugins=[
            {"spec": "", "enabled": True},  # 空 spec → continue
            {"spec": "vxbot.im.webhook:WebhookPlugin", "enabled": False},  # 禁用 → continue
            {
                "spec": "vxbot.im.telegram:TelegramPlugin",
                "enabled": True,
                "options": {"token": "t", "client": object()},
            },
            {"spec": "bad.module:NoClass", "enabled": True},  # 可选失败容错
        ],
    )
    bus = EventBus()
    build_plugins(cfg, bus)
    assert {"wecom", "task_runner", "outbound_dispatcher", "scheduler", "telegram"} <= set(bus._plugins)


def test_build_plugins_without_wecom_credentials(tmp_path):
    from vxbot.cli import build_plugins

    cfg = types.SimpleNamespace(
        wecom_bot_id="",
        wecom_secret="",
        state_dir=tmp_path,
        workdir=str(tmp_path),
        plugins=[],
        wecom_max_concurrency=2,
        wecom_task_timeout=0,
    )
    bus = EventBus()
    build_plugins(cfg, bus)
    assert "wecom" not in bus._plugins and "task_runner" in bus._plugins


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
