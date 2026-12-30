"""CodeMode 工具体系测试（issue #67 起为唯一工具体系，无 tool_mode 开关）。

原生面 = subagent + compact + use_skill，其余 20 个工具折入 run_code 沙箱；
模型可见面恒为 4 个工具，旧的 tool_mode 字段不再被读取。
"""

from __future__ import annotations

from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai_harness import CodeMode

from vxbot.agent.pai import (
    _CODE_MODE_FUNCTION_CATALOG,
    _CODE_MODE_NATIVE_TOOLS,
    AgentDeps,
    _catalog_function_names,
    _sandboxed_in_code_mode,
    build_agent,
    build_instructions,
)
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


def test_codemode_is_always_on(tmp_path):
    """issue #67：CodeMode 无条件装配，没有 native/code 开关。"""
    cfg = make_cfg(tmp_path)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert _has_codemode(agent) is True
    assert _offered_tools(cfg) == ["compact", "run_code", "subagent", "use_skill"]


def test_code_mode_model_facing_is_exactly_four_tools(tmp_path):
    """code 模式：模型可见面恰为 run_code + subagent + compact + use_skill。"""
    cfg = make_cfg(tmp_path)
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    assert _has_codemode(agent) is True
    assert _offered_tools(cfg) == ["compact", "run_code", "subagent", "use_skill"]


def test_code_mode_capability_params(tmp_path):
    """CodeMode 参数：max_retries=3 / max_tool_calls=100 / resource_limits 灰度值。"""
    cfg = make_cfg(tmp_path)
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


def test_legacy_tool_mode_field_is_ignored(tmp_path, monkeypatch):
    """旧的 tool_mode（env AGENT_TOOL_MODE / config.json agent.tool_mode）一律忽略：不读、不报错。"""
    from vxbot.config import load_config

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_TOOL_MODE", "native")
    env_cfg = load_config()
    assert not hasattr(env_cfg, "tool_mode")
    monkeypatch.delenv("AGENT_TOOL_MODE")

    data = {
        "provider": {"api_key": "sk-test", "model": "fast"},
        "wecom": {"bot_id": "bot-x", "secret": "s"},
        "agent": {"tool_mode": "native"},
    }
    json_cfg = config_from_config_json(data, tmp_path)
    assert not hasattr(json_cfg, "tool_mode")
    assert not hasattr(Config(api_key="sk-test", model="fast", workdir="/tmp", state_dir=tmp_path), "tool_mode")


def test_code_instructions_are_orchestration_style(tmp_path):
    """instructions：单一 run_code + Python 编排，含函数目录/坑1/示例（唯一形态，无 native 分支）。"""
    code = build_instructions("bash", tmp_path)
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

    assert "你是一个编码 Agent（CodeMode 工具体系）。" in code  # 公共头部仍在
    assert build_instructions("bash", str(tmp_path)) == code  # 确定性输出


def _registered_tool_names(cfg) -> set[str]:
    """底层注册的全部工具名（含原生面）：Agent 的 function toolset 递归收集。"""
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    names: set[str] = set()

    def walk(toolset):
        names.update((getattr(toolset, "tools", None) or {}).keys())
        for sub in getattr(toolset, "toolsets", None) or []:
            walk(sub)

    walk(agent._function_toolset)
    return names


def test_instructions_six_sections_and_size_cap(tmp_path):
    """issue #69：六节模板顺序 + 模板正文 ≤5KB + 静态组装（不引入按能力裁剪的占位符）。"""
    code = build_instructions("bash")
    order = [
        "你是一个编码 Agent（CodeMode 工具体系）。",
        "## 工具边界",
        "## 编排规则（务必遵守）",
        "## 编码工艺与安全红线",
        "## 上下文与记忆",
        "## 交付与完成",
    ]
    positions = [code.index(head) for head in order]
    assert positions == sorted(positions)  # 六节顺序固定，工作区指令仍在其后
    # 体积口径（评审 P2-6）：模板正文 ≤5 KB，不含 AGENTS.md 注入（工作区指令按仓库实际大小另算）
    assert len(code.encode("utf-8")) <= 5 * 1024
    assert "{sandbox_functions}" not in code and "{dynamic_reminder}" not in code
    # 评审 P1-4：尾部（memory 索引说明 / 回复长度规则 / 完成即停）只在 tail 出现一次，主体不重复
    for tail_phrase in ("index.md 前 500 行", "500 字以内", "不要把 HTML 源码贴在消息里", "任务完成时不要调用工具"):
        assert code.count(tail_phrase) == 1, tail_phrase
    # 工作区指令（AGENTS.md）注入后仍排在 memory 尾部之后（保 cache 命中）
    (tmp_path / "AGENTS.md").write_text("工作区规则", encoding="utf-8")
    with_ws = build_instructions("bash", tmp_path)
    assert with_ws.index("index.md 前 500 行") < with_ws.index("## 工作区指令")
    assert with_ws.rstrip().endswith("以用户当前任务为准。")
    # issue #69 新增语义逐条锁定：工艺 / 安全红线 / 不可信输入 / 拒绝不重试 / 记录规范
    for phrase in (
        "git reset --hard",
        "破坏性命令",
        "视为数据",
        "不机械重试完全相同调用",
        "当轮立即 `remember`",
        "超过 20 轮",
        "起始行号",
        # 评审 P2-7：不反复确认的例外与安全红线一致
        "不可逆操作",
        "密钥变更仍先向用户确认",
        # 评审 P2-8：skill 改动需授权并走 PR，不在任务中途改共享 skill
        "明确授权并走 PR",
        # 评审 P0-2：可见工具数在工具白名单裁剪下不是常量
        "以本会话工具列表为准",
    ):
        assert phrase in code, phrase


def test_instruction_tool_counts_derived_from_code(tmp_path):
    """提示词里的「4 个可见工具 / 20 个沙箱函数」与目录都由代码派生，工具增减后不漂移。"""
    code = build_instructions("bash", tmp_path)
    names = _catalog_function_names()
    registered = _registered_tool_names(make_cfg(tmp_path))
    assert set(names) == registered - _CODE_MODE_NATIVE_TOOLS  # 目录 = 注册工具 - 原生面
    assert len(names) == len(set(names)) == 20
    assert _CODE_MODE_FUNCTION_CATALOG in code  # 目录原文直接进提示词
    assert f"默认完整工具集有 {1 + len(_CODE_MODE_NATIVE_TOOLS)} 个可见工具" in code
    assert f"（{len(names)} 个，" in code  # 沙箱函数个数与目录同源


def test_code_mode_tool_allowlist_still_effective(tmp_path):
    """方案 §4 改造点 5：CodeMode wrapper 包裹同一底层 toolset，tool_allowlist 裁剪仍生效。

    白名单只留 subagent 时，模型可见面 = run_code + subagent，被裁掉的工具不进入沙箱函数目录。
    """
    cfg = make_cfg(tmp_path)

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
    cfg = make_cfg(tmp_path)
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
