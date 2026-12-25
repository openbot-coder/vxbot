"""多 provider / 多 model / 工作模型切换：配置解析、active 分发、会话覆盖。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from vxbot.agent.model_prefs import (
    clear_override,
    get_override,
    list_overrides,
    set_override,
)
from vxbot.agent.pai import resolve_active
from vxbot.config import (
    Config,
    ProviderSpec,
    _normalize_provider_spec,
    config_from_config_json,
    load_config,
    resolve_provider_fields,
)

WECOM = {"bot_id": "ww1", "secret": "s1"}


def _multi_data(**overrides):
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
    data.update(overrides)
    return data


# ── ProviderSpec ──────────────────────────────────────────────────────────────


def test_provider_spec_normalizes_and_dedups():
    spec = ProviderSpec(
        name="  OA ",
        provider_name=" OpenAI ",
        api_key="k",
        models=["gpt-4o", " gpt-4o ", "", "gpt-4o-mini"],
    )
    assert spec.name == "oa"
    assert spec.provider_name == "openai"
    assert spec.models == ["gpt-4o", "gpt-4o-mini"]


def test_normalize_provider_spec():
    spec = _normalize_provider_spec(
        {"provider_name": "DeepSeek", "api_key": "k", "base_url": "  ", "models": ["m", "m", " "]}
    )
    assert spec["name"] == "deepseek"
    assert spec["provider_name"] == "deepseek"
    assert spec["base_url"] is None
    assert spec["models"] == ["m"]


# ── config.json 解析 ──────────────────────────────────────────────────────────


def test_config_from_config_json_multi(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    assert [p.name for p in cfg.providers] == ["oa", "ds"]
    assert cfg.active_provider == "oa" and cfg.active_model == "gpt-4o"
    assert cfg.api_key == "sk-oa" and cfg.provider_name == "openai"  # 扁平字段 = 活动值
    # 切换 active 后扁平字段随之指向新 provider
    data = _multi_data(active_provider="ds", active_model="deepseek-chat")
    cfg2 = config_from_config_json(data, tmp_path)
    assert cfg2.api_key == "sk-ds" and cfg2.provider_name == "deepseek"
    assert cfg2.base_url == "https://api.deepseek.com"


def test_config_from_config_json_legacy_compat(tmp_path):
    data = {
        "provider": {
            "provider_name": "openai",
            "base_url": "https://x/v1",
            "api_key": "sk",
            "model": "fast",
        },
        "wecom": dict(WECOM),
    }
    cfg = config_from_config_json(data, tmp_path)
    assert cfg.model == "fast" and cfg.api_key == "sk" and cfg.provider_name == "openai"
    assert cfg.active_provider == "openai" and cfg.active_model == "fast"
    assert len(cfg.providers) == 1 and cfg.providers[0].name == "openai"


def test_config_active_provider_must_exist(tmp_path):
    with pytest.raises(ValidationError, match="active_provider"):
        Config(
            api_key="k",
            model="m",
            providers=[ProviderSpec(name="oa", api_key="k", models=["m"])],
            active_provider="missing",
            workdir=".",
            state_dir=tmp_path,
        )


def test_resolve_provider_fields_prefers_new_format(tmp_path):
    data = _multi_data()
    data["provider"] = {"provider_name": "legacy", "api_key": "old", "model": "old-m"}
    specs, prov = resolve_provider_fields(data)
    assert [s["name"] for s in specs] == ["oa", "ds"]
    assert prov["api_key"] == "sk-oa"  # 新格式优先，忽略旧段


def test_load_config_env_multi(monkeypatch):
    import json

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv(
        "AGENT_PROVIDERS",
        json.dumps(
            [
                {"name": "oa", "provider_name": "openai", "api_key": "k1", "models": ["m1"]},
                {"name": "ds", "provider_name": "deepseek", "api_key": "k2", "models": ["m2"]},
            ]
        ),
    )
    monkeypatch.setenv("AGENT_ACTIVE_PROVIDER", "ds")
    monkeypatch.setenv("AGENT_ACTIVE_MODEL", "m2")
    cfg = load_config()
    assert cfg.active_provider == "ds" and cfg.active_model == "m2"
    assert cfg.api_key == "k2" and cfg.model == "m2"
    assert [p.name for p in cfg.providers] == ["oa", "ds"]


# ── resolve_active / build_model ──────────────────────────────────────────────


def test_resolve_active_default_and_override(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    default = resolve_active(cfg)
    assert default["provider"] == "oa" and default["model"] == "gpt-4o"
    overridden = resolve_active(cfg, {"provider": "ds", "model": "deepseek-chat"})
    assert overridden["provider_name"] == "deepseek" and overridden["api_key"] == "sk-ds"
    assert overridden["base_url"] == "https://api.deepseek.com"
    partial = resolve_active(cfg, {"model": "gpt-4o-mini"})
    assert partial["provider"] == "oa" and partial["model"] == "gpt-4o-mini"


def test_resolve_active_fallback_flat(tmp_path):
    """无 providers（测试替身 / 旧格式）回退扁平字段。"""
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        provider_name="openai", api_key="sk", base_url="u", model="m", active_provider="", active_model="", providers=[]
    )
    active = resolve_active(cfg)
    assert active["provider_name"] == "openai" and active["api_key"] == "sk" and active["model"] == "m"


def test_build_model_uses_active(tmp_path):
    from vxbot.agent.pai import build_model

    cfg = config_from_config_json(_multi_data(), tmp_path)
    assert build_model(cfg).model_name == "gpt-4o"
    assert build_model(cfg, {"provider": "oa", "model": "gpt-4o-mini"}).model_name == "gpt-4o-mini"
    ds = build_model(cfg, {"provider": "ds", "model": "deepseek-chat"})
    assert type(ds).__name__ == "OpenAIChatModel" and ds.model_name == "deepseek-chat"


# ── model_prefs 持久化 ────────────────────────────────────────────────────────


def test_model_prefs_scope_and_global(tmp_path):
    assert get_override(tmp_path, "s1") is None
    set_override(tmp_path, "s1", "ds", "deepseek-chat")
    assert get_override(tmp_path, "s1") == {"provider": "ds", "model": "deepseek-chat"}
    assert get_override(tmp_path, "s2") is None  # 会话隔离
    set_override(tmp_path, "", "oa", "gpt-4o", global_scope=True)
    assert get_override(tmp_path, "s2") == {"provider": "oa", "model": "gpt-4o"}  # 全局兜底
    assert get_override(tmp_path, "s1") == {"provider": "ds", "model": "deepseek-chat"}  # 会话优先
    snapshot = list_overrides(tmp_path)
    assert snapshot["global"]["provider"] == "oa" and "s1" in snapshot["scopes"]
    assert clear_override(tmp_path, "s1") is True
    assert get_override(tmp_path, "s1") == {"provider": "oa", "model": "gpt-4o"}
    assert clear_override(tmp_path, "", global_scope=True) is True
    assert get_override(tmp_path, "s1") is None


def test_model_prefs_reject_empty_scope(tmp_path):
    with pytest.raises(ValueError, match="scope"):
        set_override(tmp_path, "", "oa", "gpt-4o", global_scope=False)


# ── switch_model 工具 ─────────────────────────────────────────────────────────


def test_switch_model_end_to_end(tmp_path):
    """通过 FunctionModel 脚本触发 switch_model 工具，验证覆盖落盘且不影响当前 run 模型。"""
    import asyncio

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    from tests._stream_helper import streamable_model
    from vxbot.agent.core import run_agent

    cfg = config_from_config_json(_multi_data(), tmp_path)
    calls: list = []

    def scripted(messages, info):
        calls.append(list(messages))
        # 第一轮发工具调用，后续收尾
        if len(calls) == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="switch_model",
                        args={"provider": "ds", "model": "deepseek-chat", "scope": "chat-1"},
                        tool_call_id="c1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="已切换")])

    result = asyncio.run(run_agent("切换到 deepseek", cfg, model=streamable_model(scripted), scope="chat-1"))
    assert "已切换" in result
    assert get_override(cfg.state_dir, "chat-1") == {"provider": "ds", "model": "deepseek-chat"}


def test_switch_model_invalid_provider(tmp_path):
    """非法 provider 应拒绝且不写覆盖。"""
    import asyncio

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart

    from tests._stream_helper import streamable_model
    from vxbot.agent.core import run_agent

    cfg = config_from_config_json(_multi_data(), tmp_path)
    n = [0]

    def scripted(messages, info):
        n[0] += 1
        if n[0] == 1:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="switch_model",
                        args={"provider": "nope", "model": "x", "scope": "chat-2"},
                        tool_call_id="c1",
                    )
                ]
            )
        return ModelResponse(parts=[TextPart(content="done")])

    asyncio.run(run_agent("切到不存在的", cfg, model=streamable_model(scripted), scope="chat-2"))
    assert get_override(cfg.state_dir, "chat-2") is None


# ── switch_model 各 action 分支 ──────────────────────────────────────────────


def _run_switch_tool(cfg, args, scope="chat-x"):
    """脚本回放：首轮调用 switch_model，次轮收尾；返回工具结果文本。"""
    import asyncio

    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
    from pydantic_ai.models.function import FunctionModel

    from vxbot.agent.core import AgentDeps
    from vxbot.agent.pai import build_agent

    script = [
        ModelResponse(parts=[ToolCallPart(tool_name="switch_model", args=args, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="done")]),
    ]
    seen = [0]

    def scripted(messages, info):
        seen[0] += 1
        return script[min(seen[0] - 1, len(script) - 1)]

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg, scope=scope)))
    for m in result.all_messages():
        for p in getattr(m, "parts", []):
            if isinstance(p, ToolReturnPart) and p.tool_name == "switch_model":
                return str(p.content)
    return ""


def test_switch_action_list_and_current(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    listed = _run_switch_tool(cfg, {"action": "list"}, scope="chat-x")
    assert "oa" in listed and "ds" in listed and "当前生效" in listed
    current = _run_switch_tool(cfg, {"action": "current"}, scope="chat-x")
    assert "全局默认" in current and "oa" in current
    # 有会话覆盖时 current 标记为会话覆盖
    set_override(cfg.state_dir, "chat-x", "ds", "deepseek-chat")
    current2 = _run_switch_tool(cfg, {"action": "current"}, scope="chat-x")
    assert "会话覆盖" in current2 and "ds" in current2


def test_switch_list_single_provider(tmp_path):
    """旧单 provider 配置经 Config 自动补成注册表，list 走正常分支显示一条。"""
    data = {
        "provider": {"provider_name": "openai", "api_key": "sk", "model": "m"},
        "wecom": dict(WECOM),
    }
    cfg = config_from_config_json(data, tmp_path)
    listed = _run_switch_tool(cfg, {"action": "list"}, scope="chat-y")
    assert "openai" in listed and "m" in listed and "当前生效" in listed


def test_switch_reset_actions(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    # 有覆盖时 reset 清除
    set_override(cfg.state_dir, "chat-r", "ds", "deepseek-chat")
    reset = _run_switch_tool(cfg, {"action": "reset"}, scope="chat-r")
    assert "已清除本会话" in reset and get_override(cfg.state_dir, "chat-r") is None
    # 无覆盖时 reset 返回无覆盖可清除
    reset2 = _run_switch_tool(cfg, {"action": "reset"}, scope="chat-r2")
    assert "无模型覆盖可清除" in reset2
    # 全局 reset
    set_override(cfg.state_dir, "", "ds", "deepseek-chat", global_scope=True)
    reset3 = _run_switch_tool(cfg, {"action": "reset", "global_scope": True}, scope="chat-r3")
    assert "已清除全局" in reset3


def test_switch_unknown_action_and_empty_scope(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    unknown = _run_switch_tool(cfg, {"action": "bogus"}, scope="chat-u")
    assert "未知 action" in unknown
    empty = _run_switch_tool(cfg, {"provider": "oa", "model": "gpt-4o", "scope": "  "}, scope="")
    assert "非空 scope" in empty


def test_switch_model_cross_scope_rejected(tmp_path):
    """越权校验（纪要验收 2）：显式 scope 与当前会话不同 → 拒绝且不落盘；global 层不受限。"""
    cfg = config_from_config_json(_multi_data(), tmp_path)
    # 显式跨会话 scope 被 set 拒绝，两个 scope 均无覆盖
    denied = _run_switch_tool(cfg, {"provider": "ds", "model": "deepseek-chat", "scope": "chat-b"}, scope="chat-a")
    assert "越权" in denied and "chat-b" in denied
    assert get_override(cfg.state_dir, "chat-a") is None
    assert get_override(cfg.state_dir, "chat-b") is None
    # 跨会话 reset 同样被拒（reset 分支共享归属校验）
    set_override(cfg.state_dir, "chat-b", "ds", "deepseek-chat")
    denied_reset = _run_switch_tool(cfg, {"action": "reset", "scope": "chat-b"}, scope="chat-a")
    assert "越权" in denied_reset
    assert get_override(cfg.state_dir, "chat-b") == {"provider": "ds", "model": "deepseek-chat"}
    # 全局层不受归属校验限制：显式 scope + global_scope=True 正常落全局
    allowed = _run_switch_tool(
        cfg,
        {"provider": "ds", "model": "deepseek-chat", "scope": "chat-b", "global_scope": True},
        scope="chat-a",
    )
    assert "全局" in allowed
    assert get_override(cfg.state_dir, "") == {"provider": "ds", "model": "deepseek-chat"}


def test_switch_model_explicit_own_scope_takes_effect(tmp_path):
    """回归（纪要验收 1）：显式传当前会话自己的 scope 时，target_scope 生效且仅影响该 scope。"""
    cfg = config_from_config_json(_multi_data(), tmp_path)
    ok = _run_switch_tool(cfg, {"provider": "ds", "model": "deepseek-chat", "scope": "chat-own"}, scope="chat-own")
    assert "已将会话 chat-own" in ok
    # 仅目标 scope 落盘，其它会话不受影响
    assert get_override(cfg.state_dir, "chat-own") == {"provider": "ds", "model": "deepseek-chat"}
    assert get_override(cfg.state_dir, "chat-other") is None
    # 不传 scope → 回退 deps_scope（target_scope 计算正确，set/reset 语义一致）
    fallback = _run_switch_tool(cfg, {"provider": "oa", "model": "gpt-4o"}, scope="chat-fb")
    assert "已将会话 chat-fb" in fallback
    assert get_override(cfg.state_dir, "chat-fb") == {"provider": "oa", "model": "gpt-4o"}


def test_switch_set_defaults_and_validation(tmp_path):
    cfg = config_from_config_json(_multi_data(), tmp_path)
    # provider/model 留空 → 回退 active_provider / 该 provider 首个模型
    r1 = _run_switch_tool(cfg, {}, scope="chat-d")
    assert "provider=oa / model=gpt-4o" in r1
    assert get_override(cfg.state_dir, "chat-d") == {"provider": "oa", "model": "gpt-4o"}
    # 模型不属于 provider → 拒绝
    r2 = _run_switch_tool(cfg, {"provider": "ds", "model": "not-allowed"}, scope="chat-d2")
    assert "不属于 provider" in r2
    assert get_override(cfg.state_dir, "chat-d2") is None
    # 全局切换
    r3 = _run_switch_tool(cfg, {"provider": "ds", "model": "deepseek-chat", "global_scope": True}, scope="chat-d3")
    assert "全局" in r3
    assert get_override(cfg.state_dir, "other") == {"provider": "ds", "model": "deepseek-chat"}


def test_switch_single_provider_fallback(tmp_path):
    """无 providers 注册表时：chosen_model 回退 cfg.model；缺模型则报错。"""
    data = {
        "provider": {"provider_name": "openai", "api_key": "sk", "model": "m"},
        "wecom": dict(WECOM),
    }
    cfg = config_from_config_json(data, tmp_path)
    object.__setattr__(cfg, "providers", [])  # 绕过 validator 模拟无注册表
    r = _run_switch_tool(cfg, {}, scope="chat-s")
    assert "provider=openai / model=m" in r
    object.__setattr__(cfg, "model", "")
    r2 = _run_switch_tool(cfg, {}, scope="chat-s2")
    assert "未指定模型" in r2


def test_switch_no_registry_defensive(tmp_path):
    """providers 为空时 list 给出提示；set 且无 active 也无注册表则 alias 为空。"""
    data = {
        "provider": {"provider_name": "openai", "api_key": "sk", "model": "m"},
        "wecom": dict(WECOM),
    }
    cfg = config_from_config_json(data, tmp_path)
    object.__setattr__(cfg, "providers", [])
    listed = _run_switch_tool(cfg, {"action": "list"}, scope="chat-n1")
    assert "单 provider 配置" in listed
    # active_provider 也清空：alias 走到 providers[0] if providers else ""，最终空别名
    object.__setattr__(cfg, "active_provider", "")
    r = _run_switch_tool(cfg, {"model": "m"}, scope="chat-n2")
    assert "provider=" in r  # 写入空 provider 别名，不崩溃


# ── 解析与 resolve_active 的防御分支 ──────────────────────────────────────────


def test_resolve_provider_fields_skips_non_dict_and_falls_back(tmp_path):
    data = {
        "providers": [
            "not-a-dict",
            {"name": "oa", "provider_name": "openai", "api_key": "k", "models": []},
        ],
        "active_provider": "nonexistent",  # 未命中 → 回落首个
    }
    specs, prov = resolve_provider_fields(data)
    assert [s["name"] for s in specs] == ["oa"]
    assert prov["active_provider"] == "oa"
    assert prov["active_model"] == ""  # 首个无模型 → 空


def test_resolve_active_alias_not_found_falls_back(tmp_path):
    """override 的 provider 别名不存在时，回落 cfg.active_provider 指向的 spec。"""
    cfg = config_from_config_json(_multi_data(), tmp_path)
    active = resolve_active(cfg, {"provider": "ghost"})
    assert active["provider"] == "oa"  # 回落活动 provider


def test_resolve_active_spec_without_models_uses_cfg_model(tmp_path):
    """活动 spec 无 models 时回退 cfg.model。"""
    cfg = config_from_config_json(_multi_data(), tmp_path)
    spec0 = cfg.providers[0]
    object.__setattr__(spec0, "models", [])  # ProviderSpec is frozen
    # 重建 cfg 指向无 models 的 spec
    object.__setattr__(cfg, "providers", [spec0, *cfg.providers[1:]])
    object.__setattr__(cfg, "active_model", "")
    active = resolve_active(cfg)
    assert active["model"] == cfg.model


def test_summary_flag_bool_and_string():
    from vxbot.config import _summary_flag

    assert _summary_flag(True) is True
    assert _summary_flag("yes") is True
    assert _summary_flag("no") is False


def test_load_config_env_multi_missing_key(monkeypatch):
    import json

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv(
        "AGENT_PROVIDERS",
        json.dumps([{"name": "oa", "provider_name": "openai", "api_key": "", "models": ["m"]}]),
    )
    monkeypatch.setenv("AGENT_ACTIVE_PROVIDER", "")
    monkeypatch.setenv("AGENT_ACTIVE_MODEL", "")
    with pytest.raises(SystemExit, match="活动 provider 缺少 api_key"):
        load_config()
