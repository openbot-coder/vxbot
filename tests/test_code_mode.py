"""CodeMode 工具体系重构测试（v1.0 方案 Step 1/2）。

原生面 = subagent + compact + use_skill，其余 20 个工具折入 run_code 沙箱。
默认 native 模式保持原有 23 工具可见；code 模式收敛为 4 个可见工具。
"""

from __future__ import annotations

from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import CodeMode

from vxbot.agent.pai import AgentDeps, _sandboxed_in_code_mode, build_agent, build_instructions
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


def test_selector_keeps_subagent_compact_and_use_skill_native():
    """选择器：subagent/compact/use_skill 留原生（False），其余工具折入沙箱（True）。"""

    def tool(name):
        return SimpleNamespace(name=name)

    assert _sandboxed_in_code_mode(None, tool("subagent")) is False
    assert _sandboxed_in_code_mode(None, tool("compact")) is False
    assert _sandboxed_in_code_mode(None, tool("use_skill")) is False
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


def test_code_mode_model_facing_is_exactly_four_tools(tmp_path):
    """code 模式：模型可见面恰为 run_code + subagent + compact + use_skill。"""
    cfg = make_cfg(tmp_path, tool_mode="code")
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert _has_codemode(agent) is True
    assert _offered_tools(cfg) == ["compact", "run_code", "subagent", "use_skill"]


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


def test_code_instructions_are_orchestration_style(tmp_path):
    """code 模式 instructions：单一 run_code + Python 编排，含函数目录/坑1/示例；native 保持原样。"""
    code = build_instructions("bash", tmp_path, tool_mode="code")
    assert "run_code" in code and "subagent" in code and "compact" in code
    assert "asyncio.gather" in code and "for" in code  # 并发 + 分页示例
    assert "表达式" in code and "不要写赋值" in code  # 坑 1：返回值规则
    assert "不能 import 第三方库" in code  # 硬边界
    assert "read_file" in code and "web_search" in code and "schedule_job" in code  # 函数目录
    # 沙箱避坑清单（UAT 轨迹里 5 次 retry 的根因，逐条锁定）
    assert "import asyncio" in code and "return_exceptions" in code  # asyncio 需 import + gather kwargs 限制
    assert "time" in code and ("import glob" in code or "不要 `import" in code)  # 计时不可用 + 别 import 模块
    assert "4 个可见工具" in code and "沙箱函数" in code  # 工具数口径：4 工具 / 20 函数
    assert "use_skill" in code  # use_skill 已移出沙箱，列为原生工具
    assert "速度关键" in code  # 并发约束：把多轮往返压成一轮
    # 公共尾部仍在：memory / 回复长度 / 工作区指令
    assert "index.md" in code and "500" in code
    assert "不要把 HTML 源码贴在消息里" in code

    native = build_instructions("bash", tmp_path, tool_mode="native")
    assert "你是一个编码 Agent。" in native
    assert "run_code" not in native  # native 不含编排提示
    assert build_instructions("bash", tmp_path) == native  # 默认 = native


def test_code_mode_tool_allowlist_still_effective(tmp_path):
    """方案 §4 改造点 5：CodeMode wrapper 包裹同一底层 toolset，tool_allowlist 裁剪仍生效。

    白名单只留 subagent 时，模型可见面 = run_code + subagent，被裁掉的工具不进入沙箱函数目录。
    """
    cfg = make_cfg(tmp_path, tool_mode="code")

    def offered(allowlist):
        seen: dict[str, list[str]] = {}

        def script(messages, info):
            seen["tools"] = sorted(t.name for t in info.function_tools)
            return ModelResponse(parts=[TextPart("done")])

        build_agent(cfg, model=FunctionModel(function=script), tool_allowlist=set(allowlist)).run_sync(
            "x", deps=AgentDeps(cfg=cfg)
        )
        return seen["tools"]

    assert offered({"subagent"}) == ["run_code", "subagent"]
    assert offered({"compact", "subagent"}) == ["compact", "run_code", "subagent"]
    # use_skill 是原生工具，白名单含它时作为独立可见工具出现
    assert offered({"subagent", "use_skill"}) == ["run_code", "subagent", "use_skill"]
    # 折入工具（bash）在白名单里不会变成独立可见工具，只留在 run_code 沙箱内
    assert offered({"bash", "subagent"}) == ["run_code", "subagent"]


def test_code_mode_run_code_concurrent_calls_sandboxed_tool(tmp_path):
    """端到端：code 模式下一次 run_code 内并发调用折入的 ls，结果回传且嵌套调用可追溯。

    这是重构核心收益的直接验证：一次模型往返编排多个工具、中间结果不进上下文。
    """
    (tmp_path / "probe.txt").write_text("hello", encoding="utf-8")
    cfg = make_cfg(tmp_path, tool_mode="code")
    code = "import asyncio\na, b = await asyncio.gather(ls(), ls(path='.'))\nprint('listed')\nlen(a) + len(b)"
    state: dict = {}

    def script(messages, info):
        if len(messages) == 1:
            state["tools"] = sorted(t.name for t in info.function_tools)
            return ModelResponse(parts=[ToolCallPart("run_code", {"code": code})])
        return ModelResponse(parts=[TextPart("done")])

    agent = build_agent(cfg, model=FunctionModel(function=script))
    result = agent.run_sync("列目录", deps=AgentDeps(cfg=cfg))
    (ret,) = [
        p for m in result.all_messages() for p in m.parts if isinstance(p, ToolReturnPart) and p.tool_name == "run_code"
    ]
    assert state["tools"] == ["compact", "run_code", "subagent", "use_skill"]
    nested = [c.tool_name for c in (ret.metadata or {}).get("tool_calls", {}).values()]
    assert nested == ["ls", "ls"]  # 两次折入调用都发生
    assert ret.content["result"] > 0
    assert ret.content["output"].strip() == "listed"  # 坑1：有 print 时返回 output+result
