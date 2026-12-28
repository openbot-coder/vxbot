"""CLI build_plugins 挂载 Gateway 运行时（issue #53 验收④⑦）。"""

from __future__ import annotations

from vxbot.bus import EventBus
from vxbot.cli import build_plugins
from vxbot.config import Config
from vxbot.gateway.bootstrap import GatewayRuntime


def test_build_plugins_attaches_gateway_runtime_when_enabled(tmp_path):
    cfg = Config(
        api_key="k",
        model="fast",
        workdir=str(tmp_path),
        state_dir=tmp_path,
        gateway={"enabled": True, "tick_interval": 0.02},
    )
    bus = EventBus()
    build_plugins(cfg, bus)
    runtime = getattr(bus, "gateway", None)
    assert isinstance(runtime, GatewayRuntime)
    assert runtime.heartbeat.interval == 0.02


def test_config_from_config_json_gateway_section(tmp_path):

    from vxbot.config import config_from_config_json

    data = {
        "provider": {"api_key": "k", "model": "fast"},
        "wecom": {"bot_id": "b", "secret": "s"},
        "gateway": {"enabled": True, "tick_interval": 0.05},
    }
    cfg = config_from_config_json(data, tmp_path)
    assert cfg.gateway == {"enabled": True, "tick_interval": 0.05}


def test_dispatch_gateway_cli(tmp_path, capsys):
    import json

    from vxbot.cli import _dispatch_gateway

    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "provider": {"api_key": "k", "model": "fast"},
                "wecom": {"bot_id": "b", "secret": "s"},
                "gateway": {"enabled": True, "tick_interval": 0.05},
            }
        ),
        encoding="utf-8",
    )
    assert _dispatch_gateway(["--workspace", str(tmp_path), "gateway", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert _dispatch_gateway(["--workspace", str(tmp_path), "once"]) is None
