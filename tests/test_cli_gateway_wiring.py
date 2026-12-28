"""build_plugins 与 gateway 的装配互斥测试（im.message 双消费修复）。

背景：gateway 的 AgentRunner 与遗留 TaskRunnerPlugin 都订阅 im.message，
两者同时挂载会让同一条用户消息各跑一次 agent（重复回复）。修复口径：
网关具备「执行者 + 入站渠道 + 出站凭据」三要素时由网关接管 im.message，
遗留 TaskRunnerPlugin 不再挂载；任一要素缺失则保留遗留链路，避免消息被静默丢弃。
"""

from __future__ import annotations

from vxbot.bus import MessageBus
from vxbot.cli import build_plugins
from vxbot.config import Config
from vxbot.gateway.bootstrap import ENV_GATEWAY_TOKEN
from vxbot.gateway.tokens import TokenRegistry

AGENT_RUNNER_SPEC = {"spec": "vxbot.gateway.agent_runner:AgentRunner", "enabled": True}
SCHEDULER_SPEC = {"spec": "vxbot.gateway.jobrunner:GatewayScheduler", "enabled": True}


def make_cfg(tmp_path, gateway=None) -> Config:
    return Config(
        api_key="",
        model="fast",
        workdir=str(tmp_path),
        state_dir=tmp_path,
        gateway=gateway or {},
    )


def issue_token(tmp_path, monkeypatch) -> str:
    """签发一个可用的 runtime token 并注入环境变量（bootstrap 从这里取值）。"""
    registry = TokenRegistry(tmp_path / "gateway_tokens.json")
    raw = registry.add("wiring", allowed_targets=("chat-1",), allowed_ops=("im.message", "outbound.notify"), ttl=3600)
    monkeypatch.setenv(ENV_GATEWAY_TOKEN, raw)
    return raw


def gateway_name(bus, name: str) -> bool:
    runtime = getattr(bus, "gateway", None)
    return runtime is not None and name in runtime.plugin_names


def test_gateway_disabled_keeps_legacy_task_runner(tmp_path):
    bus = MessageBus()
    build_plugins(make_cfg(tmp_path), bus)
    assert getattr(bus, "gateway", None) is None
    assert "task_runner" in bus._plugins
    assert "scheduler" in bus._plugins


def test_gateway_disabled_explicit_false_keeps_legacy_task_runner(tmp_path):
    bus = MessageBus()
    build_plugins(make_cfg(tmp_path, {"enabled": False}), bus)
    assert getattr(bus, "gateway", None) is None
    assert "task_runner" in bus._plugins


def test_gateway_takes_over_im_message_skips_legacy_task_runner(tmp_path, monkeypatch):
    issue_token(tmp_path, monkeypatch)
    cfg = make_cfg(
        tmp_path,
        {
            "enabled": True,
            "wecom_channel": True,
            "allowed_targets": ["chat-1"],
            "plugins": [AGENT_RUNNER_SPEC],
        },
    )
    bus = MessageBus()
    build_plugins(cfg, bus)
    assert gateway_name(bus, "gateway.agent_runner")
    assert gateway_name(bus, "gateway.wecom")
    # 核心断言：三要素齐备 → 遗留 TaskRunner 不挂载，im.message 只有网关一条链路
    assert "task_runner" not in bus._plugins
    # 遗留调度器与网关登记制任务来源互不重叠（工具层 schedule_job 依赖它），保持挂载
    assert "scheduler" in bus._plugins
    assert "outbound_dispatcher" in bus._plugins


def test_gateway_agent_runner_without_channel_keeps_legacy_task_runner(tmp_path, monkeypatch):
    issue_token(tmp_path, monkeypatch)
    cfg = make_cfg(tmp_path, {"enabled": True, "plugins": [AGENT_RUNNER_SPEC]})
    bus = MessageBus()
    build_plugins(cfg, bus)
    assert gateway_name(bus, "gateway.agent_runner")
    # 无入站渠道 → im.message 不会被映射成 gateway 标准信封，必须保留遗留链路
    assert "task_runner" in bus._plugins


def test_gateway_enforced_without_token_keeps_legacy_task_runner(tmp_path, monkeypatch):
    monkeypatch.delenv(ENV_GATEWAY_TOKEN, raising=False)
    cfg = make_cfg(
        tmp_path,
        {"enabled": True, "wecom_channel": True, "plugins": [AGENT_RUNNER_SPEC]},
    )
    bus = MessageBus()
    build_plugins(cfg, bus)
    assert gateway_name(bus, "gateway.agent_runner")
    # 强校验开启但无 runtime token / 登记表为空 → 网关会被 fail-closed 拒发，保留遗留链路
    assert "task_runner" in bus._plugins


def test_gateway_without_agent_runner_keeps_legacy_task_runner(tmp_path):
    cfg = make_cfg(tmp_path, {"enabled": True, "plugins": [SCHEDULER_SPEC]})
    bus = MessageBus()
    build_plugins(cfg, bus)
    assert gateway_name(bus, "gateway.scheduler")
    assert not gateway_name(bus, "gateway.agent_runner")
    assert "task_runner" in bus._plugins
