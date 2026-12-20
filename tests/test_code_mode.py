"""CodeMode 工具体系重构测试（v1.0 方案 Step 1/2）。

原生面 = subagent + compact，其余 21 个工具折入 run_code 沙箱。
默认 native 模式保持原有 23 工具可见；code 模式收敛为 3 个可见工具。
"""

from __future__ import annotations

from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import CodeMode

from vxbot.agent.pai import AgentDeps, _sandboxed_in_code_mode, build_agent
from vxbot.config import Config, config_from_config_json


def make_cfg(state_dir, **overrides):
    values = {
        "api_key": "sk-test",
        "base_url": None,
        "model": "fast",
        "provider_name": "openai",
        "temperature": 0,
        "max_steps": 5,
        "bash_timeout": 60,
        "output_limit": 8000,
        "workdir": str(state_dir),
        "state_dir": state_dir,
        "agent_shell": "auto",
        "tool_mode": "native",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _has_codemode(agent) -> bool:
    def walk(cap):
        if isinstance(cap, CodeMode):
            return True
        for sub in getattr(cap, "capabilities", None) or []:
            if walk(sub):
                return True
        return False

    return walk(agent.root_capability)


def _offered_tools(cfg) -> list[str]:
    """捕获模型可见工具面（FunctionModel 的 info.function_tools）。"""
    seen: dict[str, list[str]] = {}

    def script(messages, info):
        seen["tools"] = sorted(t.name for t in info.function_tools)
        return ModelResponse(parts=[TextPart("done")])

    build_agent(cfg, model=FunctionModel(function=script)).run_sync("x", deps=AgentDeps(cfg=cfg))
    return seen["tools"]


def test_selector_keeps_only_subagent_and_compact_native():
    """选择器：subagent/compact 留原生（False），其余工具折入沙箱（True）。"""

    def tool(name):
        return SimpleNamespace(name=name)

    assert _sandboxed_in_code_mode(None, tool("subagent")) is False
    assert _sandboxed_in_code_mode(None, tool("compact")) is False
    for name in (
        "bash",
        "ls",
        "read_file",
        "write_file",
        "web_search",
        "ask_user_question",
        "send_user_file",
        "switch_model",
        "schedule_job",
        "list_schedules",
    ):
        assert _sandboxed_in_code_mode(None, tool(name)) is True, name


def test_native_mode_default_has_no_codemode_and_all_tools(tmp_path):
    """默认 native：不挂 CodeMode，模型可见全部 23 个工具（原有行为不变）。"""
    cfg = make_cfg(tmp_path)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert _has_codemode(agent) is False
    tools = _offered_tools(cfg)
    assert len(tools) == 23
    assert "subagent" in tools and "compact" in tools and "bash" in tools
    assert "run_code" not in tools


def test_code_mode_model_facing_is_exactly_three_tools(tmp_path):
    """code 模式：模型可见面恰为 run_code + subagent + compact。"""
    cfg = make_cfg(tmp_path, tool_mode="code")
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert _has_codemode(agent) is True
    assert _offered_tools(cfg) == ["compact", "run_code", "subagent"]


def test_code_mode_capability_params(tmp_path):
    """CodeMode 参数：max_retries=3 / max_tool_calls=100 / resource_limits 灰度值。"""
    cfg = make_cfg(tmp_path, tool_mode="code")
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))

    def find(agent):
        if isinstance(agent, CodeMode):
            return agent
        for sub in getattr(agent, "capabilities", None) or []:
            found = find(sub)
            if found is not None:
                return found
        return None

    cm = find(agent.root_capability)
    assert cm is not None
    assert cm.max_retries == 3
    assert cm.max_tool_calls == 100
    assert cm.resource_limits["max_duration_seconds"] == 30
    assert cm.resource_limits["max_memory"] == 256 * 1024 * 1024
    assert cm.resource_limits["max_suspensions"] == 1000
    assert cm.allow_final_output is False


def test_config_tool_mode_both_load_paths(tmp_path, monkeypatch):
    """tool_mode 两条装载路径：env（load_config）与 config.json（config_from_config_json）。"""
    from vxbot.config import load_config

    # env 路径
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_TOOL_MODE", "code")
    env_cfg = load_config()
    assert env_cfg.tool_mode == "code"
    monkeypatch.setenv("AGENT_TOOL_MODE", "native")
    assert load_config().tool_mode == "native"
    monkeypatch.delenv("AGENT_TOOL_MODE")
    assert load_config().tool_mode == "native"  # 默认

    # config.json 路径
    data = {
        "provider": {"api_key": "sk-test", "model": "fast"},
        "wecom": {"bot_id": "bot-x", "secret": "sec-x"},
        "agent": {"tool_mode": "code"},
    }
    json_cfg = config_from_config_json(data, tmp_path)
    assert json_cfg.tool_mode == "code"
    data["agent"]["tool_mode"] = "native"
    assert config_from_config_json(data, tmp_path).tool_mode == "native"
    data["agent"].pop("tool_mode")
    assert config_from_config_json(data, tmp_path).tool_mode == "native"  # 默认


def test_config_tool_mode_field_default(tmp_path):
    """Config 字段默认值：tool_mode=native（安全回滚）。"""
    cfg = Config(api_key="sk", model="fast", workdir="/tmp", state_dir=tmp_path)
    assert cfg.tool_mode == "native"
