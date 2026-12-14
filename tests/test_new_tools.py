"""新工具回路验收：文件/联网/subagent 经 FunctionModel 脚本调用并回填。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from vxbot.agent.pai import AgentDeps, build_agent

BASE = {
    "api_key": "sk-test",
    "base_url": None,
    "model": "fast",
    "provider_name": "openai",
    "temperature": 0,
    "max_steps": 5,
    "bash_timeout": 60,
    "output_limit": 8000,
    "agent_shell": "auto",
    "wiki_stale_days": 90,
    "wiki_min_trust": "unverified",
    "compaction_fraction": 0.85,
    "context_window": 128000,
    "web_proxy": "http://proxy.example:8080",
    "web_timeout": 5,
    "web_search_engine": "bing",
    "web_max_bytes": 1024,
    "web_max_chars": 500,
    "web_allow_local": False,
    "subagent_max_steps": 3,
}


def make_cfg(tmp_path, **overrides):
    values = dict(BASE, workdir=str(tmp_path), state_dir=tmp_path)
    values.update(overrides)
    return SimpleNamespace(**values)


def run_tool(tool_name, args, tmp_path, cfg=None, deps=None, monkeypatch=None):
    cfg = cfg or make_cfg(tmp_path)
    script = [
        ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=args, tool_call_id="c1")]),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    seen = []

    def scripted(messages, info):
        seen.append(1)
        return script[min(len(seen) - 1, len(script) - 1)]

    agent = build_agent(cfg, model=FunctionModel(function=scripted))
    result = asyncio.run(agent.run("任务", deps=deps or AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    return result.output, texts


def test_file_tools_via_agent(tmp_path):
    (tmp_path / "a.txt").write_text("hello\nworld\n", encoding="utf-8")
    out, texts = run_tool("ls", {}, tmp_path)
    assert out == "完成" and "a.txt" in texts
    out, texts = run_tool("read_file", {"path": "a.txt"}, tmp_path)
    assert out == "完成" and "1: hello" in texts
    out, texts = run_tool("glob", {"pattern": "*.txt"}, tmp_path)
    assert out == "完成" and "a.txt" in texts
    out, texts = run_tool("grep", {"pattern": "hello"}, tmp_path)
    assert out == "完成" and "a.txt:1" in texts
    out, texts = run_tool("write_file", {"path": "b.txt", "content": "xyz"}, tmp_path)
    assert out == "完成" and "已写入" in texts
    out, texts = run_tool("str_replace", {"path": "b.txt", "old": "xyz", "new": "XYZ"}, tmp_path)
    assert out == "完成" and "已替换 1 处" in texts


def test_web_tools_via_agent(tmp_path, monkeypatch):
    from vxbot.agent.tools import web as wt

    class Resp:
        status_code = 200
        content = b"<html><title>T</title></html>"
        text_markdown = "## [Result](https://example.com)\nSnippet.\n[1]: https://example.com"

    class Client:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def get(self, url, **kwargs):
            return Resp()

    monkeypatch.setattr(wt.primp, "Client", Client)
    out, texts = run_tool("web_search", {"query": "python", "max_results": 1}, tmp_path)
    assert out == "完成" and "Result" in texts
    out, texts = run_tool("web_fetch", {"url": "https://example.com"}, tmp_path)
    assert out == "完成" and "Snippet" in texts

    # 覆盖 make_client 真实构造分支（不实际发请求）
    client = wt.make_client("http://p:1", 5)
    assert client is not None


def test_grep_non_file_entry(tmp_path):
    """目录内 rglob 命中非文件的边界（basic_tools.py:80 continue）。"""
    from vxbot.agent.tools.basic import grep_files

    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.txt").write_text("hit\n", encoding="utf-8")
    # glob_pattern 指定目录名时，rglob 会产出目录，被 continue 跳过
    out = grep_files("hit", ".", tmp_path, 8000, glob_pattern="sub")
    assert "无匹配" in out


def test_subagent_via_agent(tmp_path):
    """子代理复用注入的 FunctionModel，能跑通并返回最终答复。"""
    parent_script = [
        ModelResponse(
            parts=[ToolCallPart(tool_name="subagent", args={"prompt": "子任务", "max_steps": 1}, tool_call_id="c1")]
        ),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    child_script = [ModelResponse(parts=[TextPart(content="子代理答复")])]

    parent_calls = {"n": 0}
    child_calls = {"n": 0}

    def script2(messages, info):
        # 用消息条数区分：子代理首轮只有 1 条消息；父代理在工具回填后消息更多
        if len(messages) == 1 and "子任务" in str(messages[0]):
            child_calls["n"] += 1
            return child_script[0]
        parent_calls["n"] += 1
        return parent_script[min(parent_calls["n"] - 1, len(parent_script) - 1)]

    cfg = make_cfg(tmp_path)
    agent = build_agent(cfg, model=FunctionModel(function=script2))
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    assert "子代理答复" in texts  # 子代理跑过并回填到父代理
    assert child_calls["n"] >= 1


def test_subagent_returns_output(tmp_path):
    """直接调用 subagent 工具函数覆盖成功返回分支。"""
    from pydantic_ai.tools import RunContext
    from pydantic_ai.usage import RunUsage

    cfg = make_cfg(tmp_path)
    child_model = FunctionModel(function=lambda m, i: ModelResponse(parts=[TextPart(content="子结果")]))
    agent = build_agent(cfg, model=FunctionModel(function=lambda m, i: None))
    tool = agent._function_toolset.tools["subagent"]

    ctx = RunContext(deps=AgentDeps(cfg=cfg, model=child_model), model=child_model, usage=RunUsage())
    out = asyncio.run(tool.function(ctx, "子任务"))
    assert out == "子结果"


def test_subagent_disabled(tmp_path):
    """子代理不可再派发 subagent（防递归）。"""
    cfg = make_cfg(tmp_path)

    def disabled_script(messages, info):
        if any("subagent" in str(getattr(p, "tool_name", "")) for m in messages for p in getattr(m, "parts", [])):
            return ModelResponse(parts=[TextPart(content="完成")])
        return ModelResponse(parts=[ToolCallPart(tool_name="subagent", args={"prompt": "x"}, tool_call_id="c1")])

    agent = build_agent(cfg, model=FunctionModel(function=disabled_script))
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg, allow_subagent=False)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    assert "不可再派发" in texts


def test_subagent_failure(tmp_path, monkeypatch):
    """子代理构造抛错时返回失败文本。"""
    import vxbot.agent.pai as pai

    cfg = make_cfg(tmp_path)

    def failing_script(messages, info):
        if any("subagent" in str(getattr(p, "tool_name", "")) for m in messages for p in getattr(m, "parts", [])):
            return ModelResponse(parts=[TextPart(content="完成")])
        return ModelResponse(parts=[ToolCallPart(tool_name="subagent", args={"prompt": "x"}, tool_call_id="c1")])

    original = pai.build_agent

    def patched(*args, **kwargs):
        if kwargs.get("allow_subagent") is False:
            raise RuntimeError("child boom")
        return original(*args, **kwargs)

    monkeypatch.setattr(pai, "build_agent", patched)
    agent = build_agent(cfg, model=FunctionModel(function=failing_script))
    result = asyncio.run(agent.run("任务", deps=AgentDeps(cfg=cfg)))
    texts = "\n".join(str(getattr(p, "content", "")) for m in result.all_messages() for p in getattr(m, "parts", []))
    assert "子代理失败" in texts


class _FakeChannel:
    """记录 ask/send_file 调用的假 IM 通道。"""

    def __init__(self, answer="42"):
        self.answer = answer
        self.asked = []
        self.sent = []

    async def ask(self, question, options=None, timeout=300.0):
        self.asked.append((question, options, timeout))
        return self.answer

    async def send_file(self, data, filename, kind="file"):
        self.sent.append((data, filename, kind))
        return f"已发送 {filename}（{len(data)} 字节）"


def test_ask_user_question_via_agent(tmp_path):
    channel = _FakeChannel(answer="42")
    deps = AgentDeps(cfg=make_cfg(tmp_path), im=channel)
    out, texts = run_tool(
        "ask_user_question",
        {"question": "选哪个方案？", "options": ["方案A", "方案B"], "timeout": 60},
        tmp_path,
        deps=deps,
    )
    assert out == "完成" and "42" in texts
    question, options, timeout = channel.asked[0]
    assert question == "选哪个方案？" and options == ["方案A", "方案B"] and timeout == 60


def test_ask_user_question_without_channel(tmp_path):
    out, texts = run_tool("ask_user_question", {"question": "在吗？"}, tmp_path)
    assert out == "完成" and "不支持与用户交互" in texts


def test_send_user_file_via_agent(tmp_path):
    with (tmp_path / "report.md").open("w", encoding="utf-8", newline="") as f:
        f.write("# 报告\n")
    channel = _FakeChannel()
    deps = AgentDeps(cfg=make_cfg(tmp_path), im=channel)
    out, texts = run_tool("send_user_file", {"path": "report.md"}, tmp_path, deps=deps)
    assert out == "完成" and "已发送 report.md" in texts
    assert channel.sent == [("# 报告\n".encode(), "report.md", "file")]

    (tmp_path / "chart.png").write_bytes(b"PNG")
    out, texts = run_tool("send_user_file", {"path": "chart.png"}, tmp_path, deps=deps)
    assert "已发送 chart.png" in texts
    assert channel.sent[-1] == (b"PNG", "chart.png", "image")


def test_send_user_file_errors_via_agent(tmp_path):
    out, texts = run_tool("send_user_file", {"path": "nope.txt"}, tmp_path)
    assert out == "完成" and "不支持与用户交互" in texts

    channel = _FakeChannel()
    deps = AgentDeps(cfg=make_cfg(tmp_path), im=channel)
    out, texts = run_tool("send_user_file", {"path": "nope.txt"}, tmp_path, deps=deps)
    assert out == "完成" and "文件不存在" in texts
    assert not channel.sent
