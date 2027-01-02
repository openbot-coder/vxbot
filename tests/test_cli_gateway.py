"""CLI 唯一形态接线（issue #67）：启动即 gateway + codemode，gateway 段不再读。"""

from __future__ import annotations

import json

from vxbot.bus import EventBus
from vxbot.cli import build_plugins
from vxbot.config import Config
from vxbot.gateway.bootstrap import TICK_INTERVAL, GatewayRuntime


def test_build_plugins_always_attaches_gateway_runtime(tmp_path):
    cfg = Config(api_key="k", model="fast", workdir=str(tmp_path), state_dir=tmp_path)
    bus = EventBus()
    build_plugins(cfg, bus)
    runtime = getattr(bus, "gateway", None)
    assert isinstance(runtime, GatewayRuntime)
    assert runtime.heartbeat.interval == TICK_INTERVAL
    # 唯一形态固定插件清单：session_ops + agent_runner + script_scheduler + script_jobrunner
    assert {
        "gateway.session_ops",
        "gateway.agent_runner",
        "gateway.script_scheduler",
        "gateway.script_jobrunner",
    } <= set(runtime.plugin_names)


def test_config_ignores_gateway_section(tmp_path):
    from vxbot.config import config_from_config_json

    data = {
        "provider": {"api_key": "k", "model": "fast"},
        "wecom": {"bot_id": "b", "secret": "s"},
        "gateway": {"enabled": False, "tick_interval": 0.05},
    }
    cfg = config_from_config_json(data, tmp_path)
    assert not hasattr(cfg, "gateway")  # 存量 gateway 段一律忽略


def test_dispatch_gateway_cli(tmp_path, capsys):
    from vxbot.cli import _dispatch_gateway

    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "provider": {"api_key": "k", "model": "fast"},
                "wecom": {"bot_id": "b", "secret": "s"},
                "gateway": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    assert _dispatch_gateway(["--workspace", str(tmp_path), "gateway", "status"]) == 0
    # 存量 gateway.enabled=false 同样被忽略：state 恒为启用
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert _dispatch_gateway(["--workspace", str(tmp_path), "once"]) is None
