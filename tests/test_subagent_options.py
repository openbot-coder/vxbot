"""subagent 指定模型 / 工具白名单：解析、构建、裁剪、端到端回路。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.tools import RunContext
from pydantic_ai.usage import RunUsage

import vxbot.agent.pai as pai
from vxbot.agent.core import AgentDeps
from vxbot.agent.pai import _resolve_subagent_model, build_agent
from vxbot.config import config_from_config_json

WECOM = {"bot_id": "ww1", "secret": "s1"}


def _multi_cfg(tmp_path):
    data = {
        "providers": [
            {
                "name": "oa",
                "provider_name": "openai",
                "base_url": "https://api.openai.com/v1",
                "api_key": "sk-oa",
                "models": ["gpt-4o", "gpt-4o-mini"],
            },
            {
                "name": "ds",
                "provider_name": "deepseek",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-ds",
                "models": ["deepseek-chat"],
            },
        ],
        "active_provider": "oa",
        "active_model": "gpt-4o",
        "wecom": dict(WECOM),
    }
    return config_from_config_json(data, tmp_path)


def _legacy_cfg(tmp_path):
    data = {
        "provider": {"provider_name": "openai", "api_key": "sk", "model": "m"},
        "wecom": dict(WECOM),
    }
    return config_from_config_json(data, tmp_path)


def _child_model():
    return FunctionModel(function=lambda m, i: ModelResponse(parts=[TextPart(content="子结果")]))


def _run_tool(cfg, args, *, child_model=None, deps_extra=None):
    """直接调用 subagent 工具函数，返回文本。"""
    cm = child_model or _child_model()
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    tool = agent._function_toolset.tools["subagent"]
    deps_kwargs = dict(cfg=cfg, model=cm)
    if deps_extra:
        deps_kwargs.update(deps_extra)
    ctx = RunContext(deps=AgentDeps(**deps_kwargs), model=cm, usage=RunUsage())
    return asyncio.run(tool.function(ctx, **args))


# ── build_agent 工具白名单 ────────────────────────────────────────────────────


def test_build_agent_allowlist_filters(tmp_path):
    cfg = _multi_cfg(tmp_path)
    m = FunctionModel(function=lambda msgs, info: None)
    full = set(build_agent(cfg, model=m)._function_toolset.tools)
    cut = set(build_agent(cfg, model=m, tool_allowlist={"read_file", "grep"})._function_toolset.tools)
    assert cut == {"read_file", "grep"}
    assert cut < full


def test_build_agent_allowlist_empty_clears_all(tmp_path):
    cfg = _multi_cfg(tmp_path)
    m = FunctionModel(function=lambda msgs, info: None)
    cut = set(build_agent(cfg, model=m, tool_allowlist=set())._function_toolset.tools)
    assert cut == set()


def test_build_agent_allowlist_none_keeps_all(tmp_path):
    cfg = _multi_cfg(tmp_path)
    m = FunctionModel(function=lambda msgs, info: None)
    full = set(build_agent(cfg, model=m)._function_toolset.tools)
    same = set(build_agent(cfg, model=m, tool_allowlist=None)._function_toolset.tools)
    assert same == full
    assert "subagent" in full


# ── _resolve_subagent_model ───────────────────────────────────────────────────


def test_resolve_no_params_inherits(tmp_path):
    cfg = _multi_cfg(tmp_path)
    sentinel = object()
    got, err = _resolve_subagent_model(cfg, None, None, sentinel)
    assert got is sentinel and err is None


def test_resolve_bad_provider(tmp_path):
    cfg = _multi_cfg(tmp_path)
    got, err = _resolve_subagent_model(cfg, "ghost", None, object())
    assert got is None and "provider 'ghost' 不存在" in err and "oa, ds" in err


def test_resolve_bad_model_for_provider(tmp_path):
    cfg = _multi_cfg(tmp_path)
    got, err = _resolve_subagent_model(cfg, "oa", "deepseek-chat", object())
    assert got is None and "不属于 provider oa" in err and "gpt-4o" in err


def test_resolve_valid_provider_model_builds(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    seen = {}

    def fake_build(c, override=None):
        seen.update(override or {})
        return "BUILT"

    monkeypatch.setattr(pai, "build_model", fake_build)
    got, err = _resolve_subagent_model(cfg, "DS", "deepseek-chat", object())
    assert err is None and got == "BUILT"
    assert seen == {"provider": "ds", "model": "deepseek-chat"}  # 别名归一化小写


def test_resolve_model_only_uses_active_provider(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    seen = {}
    monkeypatch.setattr(pai, "build_model", lambda c, ov=None: seen.update(ov or {}) or "BUILT")
    got, err = _resolve_subagent_model(cfg, None, "gpt-4o-mini", object())
    assert err is None and got == "BUILT" and seen == {"model": "gpt-4o-mini"}


def test_resolve_provider_only_fills_first_model(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    seen = {}
    monkeypatch.setattr(pai, "build_model", lambda c, ov=None: seen.update(ov or {}) or "BUILT")
    got, err = _resolve_subagent_model(cfg, "oa", None, object())
    assert err is None and got == "BUILT" and seen == {"provider": "oa"}


def test_resolve_legacy_single_provider(tmp_path, monkeypatch):
    cfg = _legacy_cfg(tmp_path)
    seen = {}
    monkeypatch.setattr(pai, "build_model", lambda c, ov=None: seen.update(ov or {}) or "BUILT")
    got, err = _resolve_subagent_model(cfg, "openai", "m", object())
    assert err is None and got == "BUILT" and seen == {"provider": "openai", "model": "m"}


def test_resolve_legacy_rejects_other_provider(tmp_path):
    cfg = _legacy_cfg(tmp_path)
    object.__setattr__(cfg, "providers", [])  # 真正无注册表（Config 会把旧格式补成注册表）
    got, err = _resolve_subagent_model(cfg, "deepseek", None, object())
    assert got is None and "单 provider 配置" in err and "openai" in err


def test_resolve_model_only_legacy_no_validation(tmp_path, monkeypatch):
    """旧单 provider 无注册表时，model 任意名字都放行。"""
    cfg = _legacy_cfg(tmp_path)
    object.__setattr__(cfg, "providers", [])
    seen = {}
    monkeypatch.setattr(pai, "build_model", lambda c, ov=None: seen.update(ov or {}) or "BUILT")
    got, err = _resolve_subagent_model(cfg, None, "anything", object())
    assert err is None and seen == {"model": "anything"}


def test_resolve_provider_with_models_empty(tmp_path, monkeypatch):
    """provider 的 models 为空时跳过 model 归属校验。"""
    cfg = _multi_cfg(tmp_path)
    object.__setattr__(cfg.providers[0], "models", [])
    seen = {}
    monkeypatch.setattr(pai, "build_model", lambda c, ov=None: seen.update(ov or {}) or "BUILT")
    got, err = _resolve_subagent_model(cfg, "oa", "custom-model", object())
    assert err is None and seen == {"provider": "oa", "model": "custom-model"}


# ── subagent 工具端到端 ───────────────────────────────────────────────────────


def test_subagent_inherits_by_default(tmp_path):
    cfg = _multi_cfg(tmp_path)
    assert _run_tool(cfg, {"prompt": "task"}) == "子结果"


def test_subagent_specified_model_builds_and_runs(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    seen = {}

    def fake_build(c, override=None):
        seen.update(override or {})
        return _child_model()

    monkeypatch.setattr(pai, "build_model", fake_build)
    out = _run_tool(cfg, {"prompt": "task", "provider": "ds", "model": "deepseek-chat"})
    assert out == "子结果" and seen == {"provider": "ds", "model": "deepseek-chat"}


def test_subagent_bad_provider_returns_error(tmp_path):
    cfg = _multi_cfg(tmp_path)
    out = _run_tool(cfg, {"prompt": "task", "provider": "ghost"})
    assert "不存在" in out


def test_subagent_bad_model_returns_error(tmp_path):
    cfg = _multi_cfg(tmp_path)
    out = _run_tool(cfg, {"prompt": "task", "provider": "oa", "model": "deepseek-chat"})
    assert "不属于" in out


def test_subagent_tools_allowlist_reaches_child(tmp_path, monkeypatch):
    """tools 白名单传给子代理的 build_agent，子代理仅保留指定工具。"""
    cfg = _multi_cfg(tmp_path)
    captured = {}
    original = pai.build_agent

    def spy_build_agent(c, model=None, **kwargs):
        captured.update(kwargs)
        return original(c, model=model, **kwargs)

    monkeypatch.setattr(pai, "build_agent", spy_build_agent)
    out = _run_tool(cfg, {"prompt": "task", "tools": ["read_file", "grep"]})
    assert out == "子结果"
    assert captured["allow_subagent"] is False
    assert captured["tool_allowlist"] == {"read_file", "grep"}


def test_subagent_no_tools_passes_none(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)
    captured = {}
    original = pai.build_agent

    def spy_build_agent(c, model=None, **kwargs):
        captured.update(kwargs)
        return original(c, model=model, **kwargs)

    monkeypatch.setattr(pai, "build_agent", spy_build_agent)
    _run_tool(cfg, {"prompt": "task"})
    assert captured.get("tool_allowlist") is None


def test_subagent_empty_tools_becomes_none(tmp_path, monkeypatch):
    """tools=[] 为空列表时不裁剪（allowlist=None），保持全部工具。"""
    cfg = _multi_cfg(tmp_path)
    captured = {}
    original = pai.build_agent

    def spy_build_agent(c, model=None, **kwargs):
        captured.update(kwargs)
        return original(c, model=model, **kwargs)

    monkeypatch.setattr(pai, "build_agent", spy_build_agent)
    _run_tool(cfg, {"prompt": "task", "tools": []})
    assert captured.get("tool_allowlist") is None


def test_subagent_disabled_guard(tmp_path):
    cfg = _multi_cfg(tmp_path)
    out = _run_tool(cfg, {"prompt": "task"}, deps_extra={"allow_subagent": False})
    assert "不可再派发" in out


def test_subagent_failure_wrapped(tmp_path, monkeypatch):
    cfg = _multi_cfg(tmp_path)

    def boom(c, model=None, **kwargs):
        if kwargs.get("allow_subagent") is False:
            raise RuntimeError("child boom")
        return build_agent(c, model=model, **kwargs)

    monkeypatch.setattr(pai, "build_agent", boom)
    out = _run_tool(cfg, {"prompt": "task"})
    assert "子代理失败" in out and "child boom" in out
