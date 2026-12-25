"""vxbot 的端到端与单元测试：不需要网络、不需要 Docker，全部用假 WS / 假模型客户端。"""

import asyncio
import builtins
import inspect
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aibot import WSClient
from pydantic import ValidationError
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
    UserPromptPart,
)
from pydantic_ai.usage import RequestUsage

from tests._stream_helper import streamable_model
from vxbot import cli as cli_mod
from vxbot import init_wizard as wizard
from vxbot.agent import core as agent_core
from vxbot.agent import pai as pai_mod
from vxbot.agent import runner as runner_mod
from vxbot.agent.runner import TaskRunner
from vxbot.agent.tools import shell as tools_mod
from vxbot.bus import MessageBus
from vxbot.cli import _run_service
from vxbot.cli import main as cli_main
from vxbot.config import config_from_config_json, load_config, read_config_json, write_config_json
from vxbot.im.base import InboundMessage, MediaRef
from vxbot.im.wecom import bridge as bridge_mod
from vxbot.im.wecom import token as token_mod
from vxbot.im.wecom.bridge import StreamSession, WeComBridge, format_progress, wecom_allow_match

_REAL_SLEEP = asyncio.sleep


async def _fast_sleep(delay, *args, **kwargs):
    """测试用：把秒级等待压成 0，重试用例不必真的等。"""
    return await _REAL_SLEEP(0)


def make_cfg(state_dir, **overrides):
    values = {
        "api_key": "sk-test",
        "base_url": None,
        "model": "fast",
        "temperature": 0,
        "max_steps": 5,
        "bash_timeout": 60,
        "output_limit": 8000,
        "workdir": str(state_dir),
        "state_dir": state_dir,
        "wecom_bot_id": "",
        "wecom_secret": "",
        "wecom_ws_url": "wss://example.invalid",
        "wecom_heartbeat": 30,
        "wecom_reconnect_delay": 5,
        "wecom_max_concurrency": 2,
        "wecom_bot_name": "vxbot",
        "wecom_allow_from": "*",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def session_entries_text(state_dir) -> str:
    """读 SQLite 会话库里的全部 entry JSON（替代旧 entries.jsonl 扫描）。"""
    import sqlite3

    db = Path(state_dir) / "sessions.db"
    if not db.exists():
        return ""
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT entry_json FROM entries").fetchall()
    finally:
        conn.close()
    return "\n".join(row[0] for row in rows)


class ScriptModel:
    """按脚本回放 ModelResponse；记录每轮收到的消息历史（FunctionModel 内核）。"""

    def __init__(self, responses):
        self.responses = responses
        self.calls: list[list[ModelMessage]] = []
        self.model = streamable_model(self._next)

    def _next(self, messages, info):
        self.calls.append(list(messages))
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        return self.responses[index]


def model_reply(content="", tool_calls=None, finish_reason="stop", prompt=0, output=0, cached=0):
    parts = []
    if content:
        parts.append(TextPart(content=content))
    parts.extend(tool_calls or [])
    return ModelResponse(
        parts=parts,
        finish_reason=finish_reason,
        usage=RequestUsage(input_tokens=prompt, output_tokens=output, cache_read_tokens=cached),
    )


def tool_part(call_id, command, description):
    return ToolCallPart(tool_name="bash", args={"command": command, "description": description}, tool_call_id=call_id)


# ---------------------------------------------------------------------------
# Agent 主循环
# ---------------------------------------------------------------------------


def test_function_calling_flow(tmp_path):
    progress = []
    script = ScriptModel(
        [
            model_reply(tool_calls=[tool_part("c1", "echo hello", "打印问候")], prompt=25000, output=5000, cached=8000),
            model_reply("已完成：打印了 hello", prompt=10000, output=5000, cached=2000),
        ]
    )

    result = asyncio.run(
        agent_core.run_agent("测试任务", make_cfg(tmp_path), on_progress=progress.append, model=script.model)
    )

    assert result.startswith("已完成：打印了 hello\n\n————————————\n已完成，共 2 步")
    assert "tokens: 输入 3.50 万，缓存 1.00 万，输出 1.00 万" in result
    assert len(script.calls) == 2
    history_text = "\n".join(str(m) for m in script.calls[1])
    assert "hello" in history_text  # 工具结果回填进第二轮上下文
    assert "[harness] turn" not in history_text  # 状态行已移出历史，只走企微进度
    phases = [event["phase"] for event in progress]
    assert phases[:3] == ["waiting_model", "running_tool", "tool_done"]
    assert progress[1]["turn"] == 1 and progress[1]["command"] == "echo hello"
    assert progress[2]["description"] == "打印问候"
    assert "hello" in progress[2]["output"]
    # 等模型那一条要带上刚回报的命令与输出，而不是只说"等待"
    assert progress[3]["phase"] == "waiting_model"
    assert progress[3]["command"] == "echo hello" and "hello" in progress[3]["output"]
    assert progress[2]["input_tokens"] == 25000 and progress[3]["output_tokens"] == 5000


def test_run_agent_emits_answer_delta_tokens(tmp_path):
    """event_stream_handler 把最终答案的文本增量逐块 emit（供企微逐 token 替换气泡）。"""
    progress = []
    answer = "这是最终答案"
    script = ScriptModel([model_reply(answer)])
    asyncio.run(agent_core.run_agent("流式任务", make_cfg(tmp_path), on_progress=progress.append, model=script.model))
    deltas = [event["delta"] for event in progress if event.get("phase") == "answer_delta"]
    assert deltas  # 至少一块
    assert "".join(deltas) == answer  # 逐块拼接 == 完整答案，无丢失无重复
    assert len(deltas) > 1  # 确实逐块 emit，而非一次性整段


def test_run_agent_resumes_session_and_wraps_model_errors(tmp_path):
    """同任务复跑续上下文（load_latest）+ 模型异常转诊断文本。"""
    script = ScriptModel([model_reply("第一轮完成")])
    first = asyncio.run(agent_core.run_agent("续跑任务", make_cfg(tmp_path), model=script.model))
    assert first.startswith("第一轮完成")

    script2 = ScriptModel([model_reply("第二轮完成")])
    second = asyncio.run(agent_core.run_agent("续跑任务", make_cfg(tmp_path), model=script2.model))
    assert second.startswith("第二轮完成")
    history_text = "\n".join(str(m) for m in script2.calls[0])
    assert "第一轮完成" in history_text  # 旧会话恢复进上下文

    def boom(messages, info):
        raise RuntimeError("model exploded")

    result = asyncio.run(agent_core.run_agent("失败任务", make_cfg(tmp_path), model=streamable_model(boom)))
    assert result.startswith("LLM 调用失败，任务未完成")


def test_run_agent_scope_continuity_per_chat(tmp_path):
    """scope 由调用方给定（IM 按 chat）：追问续接同一会话，不同 chat 互不污染。"""
    first_script = ScriptModel([model_reply("A 是 1")])
    first = asyncio.run(
        agent_core.run_agent("A 是什么？", make_cfg(tmp_path), model=first_script.model, scope="single:u1")
    )
    assert first.startswith("A 是 1")

    # 同 chat 追问：任务文本不同，但历史应续上（这就是短期记忆）
    follow_script = ScriptModel([model_reply("记得，A 是 1")])
    asyncio.run(agent_core.run_agent("那 B 呢？", make_cfg(tmp_path), model=follow_script.model, scope="single:u1"))
    follow_history = "\n".join(str(m) for m in follow_script.calls[0])
    assert "A 是 1" in follow_history

    # 不同 chat：互不污染
    other_script = ScriptModel([model_reply("不知道")])
    asyncio.run(agent_core.run_agent("那 B 呢？", make_cfg(tmp_path), model=other_script.model, scope="single:u2"))
    other_history = "\n".join(str(m) for m in other_script.calls[0])
    assert "A 是 1" not in other_history


def test_run_agent_saves_partial_conversation_on_failure(tmp_path):
    """失败回合保底落盘：已执行的工具回合不丢，同任务复跑续上。"""
    seen = []

    def flaky(messages, info):
        seen.append(len(messages))
        if len(seen) == 1:
            return model_reply(tool_calls=[tool_part("c1", "echo saved", "跑一下")])
        raise RuntimeError("model exploded")

    result = asyncio.run(agent_core.run_agent("保底任务", make_cfg(tmp_path), model=streamable_model(flaky)))
    assert result.startswith("LLM 调用失败，任务未完成")

    script = ScriptModel([model_reply("复跑完成")])
    second = asyncio.run(agent_core.run_agent("保底任务", make_cfg(tmp_path), model=script.model))
    assert second.startswith("复跑完成")
    history_text = "\n".join(str(m) for m in script.calls[0])
    assert "saved" in history_text  # 失败前的工具回合仍在会话里


def test_run_agent_cancel_saves_partial(tmp_path):
    """取消（超时路径）也保底落盘：CancelledError 不是 Exception，走 BaseException 分支。"""

    def cancelled(messages, info):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent_core.run_agent("取消任务", make_cfg(tmp_path), model=streamable_model(cancelled)))

    entries_text = session_entries_text(tmp_path)
    assert "取消任务" in entries_text


def test_task_timeout_awaits_cancel_cleanup(tmp_path, monkeypatch):
    """超时取消后要 await 收尾完成（保底落盘/清理），不能撒手不管 cancelled task。"""
    cleaned = []

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        try:
            await asyncio.sleep(1)
        finally:
            cleaned.append(task)
        return "x"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        cfg = make_cfg(tmp_path, wecom_task_timeout=0.05)
        bus = MessageBus()
        TaskRunner(cfg, bus)
        results = []
        bus.on("agent.result", lambda payload: results.append(payload.text))
        bus.emit("im.message", InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"))
        await bus.drain()
        return results

    assert asyncio.run(scenario()) == ["任务超过最长执行时间，已终止。"]
    assert cleaned == ["t"]  # finally 跑完了才算收尾完成


def test_progress_callback_survives_worker_thread(tmp_path, monkeypatch):
    """工具进度回调从 AnyIO 工作线程发起：必须经 call_soon_threadsafe 回到事件循环上总线。"""

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        def emit_from_worker_thread():
            on_progress({"phase": "running_tool", "turn": 1, "description": "跑一下", "command": "echo hi"})
            return "ok"

        await asyncio.to_thread(emit_from_worker_thread)  # 模拟同步工具的工作线程环境
        return "done"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        cfg = make_cfg(tmp_path)
        bus = MessageBus()
        TaskRunner(cfg, bus)
        events = []
        bus.on("agent.progress", lambda payload: events.append(payload.event))
        bus.emit("im.message", InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"))
        await bus.drain()
        return events

    events = asyncio.run(scenario())
    assert events and events[0]["phase"] == "running_tool"  # 不是被"进度回调异常"吞掉


def test_run_agent_hits_step_limit_without_fresh_session(tmp_path):
    """步数上限：返回诊断文本；已捕获的回合（至少用户请求）保底落盘。"""
    script = ScriptModel([model_reply("不该到这")])
    cfg = make_cfg(tmp_path, max_steps=0)

    result = asyncio.run(agent_core.run_agent("步数上限", cfg, model=script.model))

    assert result.startswith("已达最大步数")
    entries_text = session_entries_text(tmp_path)
    assert "步数上限" in entries_text  # 用户请求已保底，复跑可续


def test_empty_reply_nudges_then_recovers(tmp_path):
    script = ScriptModel([model_reply(""), model_reply("好的")])

    result = asyncio.run(agent_core.run_agent("空回复恢复", make_cfg(tmp_path), model=script.model))

    assert result.startswith("好的")
    # nudge 以 retry feedback 随重试请求送达模型（request-scoped，不再永久留在 user 历史）
    assert any("不要留空" in str(m) for m in script.calls[1])


def test_empty_reply_limit_returns_diagnostic(tmp_path):
    script = ScriptModel([model_reply("  ")])

    result = asyncio.run(agent_core.run_agent("空回复终止", make_cfg(tmp_path), model=script.model))

    assert "3 轮空回复" in result
    assert len(script.calls) == pai_mod.EMPTY_LIMIT


def test_truncated_reply_continues_instead_of_returning(tmp_path):
    script = ScriptModel([model_reply("答案写到一半", finish_reason="length"), model_reply("完整的最终答案")])

    result = asyncio.run(agent_core.run_agent("截断任务", make_cfg(tmp_path), model=script.model))

    assert result.startswith("完整的最终答案")
    history_text = "\n".join(str(m) for m in script.calls[1])
    assert "答案写到一半" in history_text  # 半截内容保留在上下文里
    assert "被截断" in history_text  # 截断提示送达模型
    entries_text = session_entries_text(tmp_path)
    assert "完整的最终答案" in entries_text  # session 落盘含最终答复


def test_result_footer_reports_steps_time_tokens(tmp_path):
    script = ScriptModel(
        [
            model_reply(tool_calls=[tool_part("c1", "echo hi", "跑一下")], prompt=250_000, output=5_000, cached=40_000),
            model_reply("干完了", prompt=1_000_000, output=10_000, cached=10_000),
        ]
    )

    result = asyncio.run(agent_core.run_agent("尾巴测试", make_cfg(tmp_path), model=script.model))

    assert result.startswith("干完了\n\n————————————\n已完成，共 2 步")
    assert "tokens: 输入 125.00 万，缓存 5.00 万，输出 1.50 万" in result


# ---------------------------------------------------------------------------
# 命令执行（bash / cmd / powershell）
# ---------------------------------------------------------------------------


def test_resolve_shell_config_and_platform(tmp_path):
    assert tools_mod.resolve_shell(make_cfg(tmp_path, agent_shell="cmd"), platform="nt") == "cmd"
    assert tools_mod.resolve_shell(make_cfg(tmp_path, agent_shell="powershell"), platform="posix") == "powershell"
    assert tools_mod.resolve_shell(make_cfg(tmp_path, agent_shell="auto"), platform="nt") == "powershell"
    assert tools_mod.resolve_shell(make_cfg(tmp_path, agent_shell="auto"), platform="posix") == "bash"
    assert tools_mod.resolve_shell(make_cfg(tmp_path, agent_shell=""), platform="nt") == "powershell"


def test_build_argv_per_shell():
    assert tools_mod.build_command_line("echo hi", "bash") == ["bash", "-c", "echo hi"]
    line = tools_mod.build_command_line("echo hi", "cmd", platform="nt")
    assert line.startswith("cmd /d /c chcp 65001") and line.endswith("echo hi")
    line = tools_mod.build_command_line("echo hi", "powershell", platform="nt")
    assert line.startswith("powershell -NoProfile -NonInteractive -Command [Console]::OutputEncoding")
    assert line.endswith("echo hi")
    assert tools_mod.build_command_line("echo hi", "powershell", platform="posix").startswith("pwsh ")


def test_run_command_uses_platform_shell(tmp_path):
    result = tools_mod.run_command("echo vxbot-shell-ok", make_cfg(tmp_path))
    assert "vxbot-shell-ok" in result


def test_run_command_stdin_not_inherited(tmp_path):
    """子进程 stdin 接 DEVNULL：读 stdin 的命令立刻 EOF，不会卡住等终端回车。"""
    code = "import sys; data=sys.stdin.read(); print('eof' if data=='' else 'got:'+data[:8])"
    # 用 sys.executable 而非裸 python：Linux runner 只有 python3，Windows 有 python
    result = tools_mod.run_command(f'"{sys.executable}" -c "{code}"', make_cfg(tmp_path, bash_timeout=5))
    assert "eof" in result


def test_workspace_instructions_last_for_cache(tmp_path):
    """工作区指令放最后：变化时只影响自身，前面稳定前缀保持 cache 命中。"""
    (tmp_path / "AGENTS.md").write_text("缓存顺序标记", encoding="utf-8")
    prompt = pai_mod.build_instructions("bash", tmp_path)
    assert prompt.rstrip().endswith("以用户当前任务为准。")
    assert prompt.index("长期记忆库（memory）") < prompt.index("## 工作区指令（来自 AGENTS.md）")


def test_workspace_agents_md_injected(tmp_path):
    (tmp_path / "AGENTS.md").write_text("工作区规则：先跑测试再提交。", encoding="utf-8")
    prompt = pai_mod.build_instructions("bash", tmp_path)
    assert "## 工作区指令（来自 AGENTS.md）" in prompt
    assert "工作区规则：先跑测试再提交。" in prompt
    assert "以用户当前任务为准" in prompt


def test_workspace_agents_md_strict_case_and_missing(tmp_path):
    (tmp_path / "agents.md").write_text("小写文件不应被读取", encoding="utf-8")
    prompt = pai_mod.build_instructions("bash", tmp_path)
    assert "小写文件不应被读取" not in prompt
    assert "## 工作区指令（来自 AGENTS.md）" not in prompt
    assert "## 工作区指令（来自 AGENTS.md）" not in pai_mod.build_instructions("bash", tmp_path / "missing")


def test_workspace_agents_md_empty_skipped(tmp_path):
    (tmp_path / "AGENTS.md").write_text("  \n", encoding="utf-8")
    assert "## 工作区指令（来自 AGENTS.md）" not in pai_mod.build_instructions("bash", tmp_path)


def test_workspace_agents_md_full_content(tmp_path):
    (tmp_path / "AGENTS.md").write_text("\n".join(f"rule {i}" for i in range(500)), encoding="utf-8")
    prompt = pai_mod.build_instructions("bash", tmp_path)
    assert "rule 499" in prompt
    assert "截断" not in prompt


def test_prompt_follows_shell_and_memory_clause(tmp_path):
    prompt = pai_mod.build_instructions("powershell")
    assert "PowerShell 命令" in prompt and "bash 语法" in prompt
    assert "memory.md" not in prompt
    prompt = pai_mod.build_instructions("cmd")
    assert "cmd 命令" in prompt
    prompt = pai_mod.build_instructions("bash")
    assert "bash 命令" in prompt
    assert "index.md" in prompt and "500" in prompt  # memory 始终开启
    assert "500 字" in prompt and "HTML" in prompt  # 最终回复偏好


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def test_config_round_defaults_and_validation(monkeypatch):
    from pydantic import ValidationError

    from vxbot.config import load_config

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for name in ("AGENT_CONTEXT_WINDOW", "MAX_IMPORT_ROUNDS", "MIN_KEEP_ROUNDS"):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config()
    assert cfg.context_window == 128000
    assert cfg.max_import_rounds == 100 and cfg.min_keep_rounds == 50
    monkeypatch.setenv("MAX_IMPORT_ROUNDS", "50")
    monkeypatch.setenv("MIN_KEEP_ROUNDS", "50")
    with pytest.raises(ValidationError):
        load_config()


def test_load_config_defaults(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    for name in (
        "OPENAI_MODEL",
        "OPENAI_TEMPERATURE",
        "AGENT_MAX_STEPS",
        "AGENT_SHELL",
        "AGENT_PROVIDER",
        "WECOM_WS_URL",
        "AGENT_STATE_DIR",
        "BASH_WORKDIR",
    ):
        monkeypatch.setenv(name, "")

    cfg = load_config()

    assert cfg.model == "gpt-4o-mini"
    assert cfg.provider_name == "openai"
    assert cfg.temperature == 0
    assert cfg.max_steps == 1000
    assert cfg.agent_shell == "auto"
    assert cfg.wecom_ws_url == "wss://openws.work.weixin.qq.com"
    assert cfg.state_dir == Path.cwd() / ".vxbot"
    assert cfg.workdir == os.getcwd()


def test_load_config_requires_api_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(SystemExit, match="OPENAI_API_KEY"):
        load_config()


def test_config_json_roundtrip(tmp_path):
    path = tmp_path / "config.json"
    write_config_json(path, {"provider": {"provider_name": "p"}})

    assert read_config_json(path) == {"provider": {"provider_name": "p"}}
    assert read_config_json(tmp_path / "nope.json") == {}


def test_config_from_config_json(tmp_path):
    workspace = tmp_path / "ws"
    data = {
        "provider": {
            "provider_name": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key": "sk-x",
            "model": "fast",
        },
        "wecom": {"bot_id": "ww1", "secret": "s1", "bot_name": "小助", "admin_userid": "u1", "allow_from": "u1,u2"},
        "agent": {"max_steps": 1000, "temperature": 0.2},
    }

    cfg = config_from_config_json(data, workspace)

    assert cfg.model == "fast" and cfg.api_key == "sk-x"
    assert cfg.provider_name == "openai"
    assert cfg.wecom_bot_id == "ww1" and cfg.wecom_bot_name == "小助"
    assert cfg.wecom_allow_from == "u1,u2"
    assert cfg.max_steps == 1000 and cfg.temperature == 0.2
    assert cfg.workdir == str(workspace) and cfg.state_dir == workspace / ".vxbot"
    assert cfg.agent_shell == "auto"

    data["provider"]["provider_name"] = "Anthropic"
    assert config_from_config_json(data, workspace).provider_name == "anthropic"
    data["provider"].pop("provider_name")
    assert config_from_config_json(data, workspace).provider_name == "openai"

    assert config_from_config_json(data, workspace).compaction_fraction == 0.85  # 默认值
    data["agent"]["compaction_fraction"] = 0.5
    assert config_from_config_json(data, workspace).compaction_fraction == 0.5

    assert config_from_config_json(data, workspace).context_window == 128000  # 默认真实窗口
    data["agent"]["context_window"] = 200_000
    assert config_from_config_json(data, workspace).context_window == 200_000
    with pytest.raises(SystemExit, match="context_window"):
        config_from_config_json({**data, "agent": {**data["agent"], "context_window": 0}}, workspace)
    with pytest.raises(SystemExit, match="context_window"):
        config_from_config_json({**data, "agent": {**data["agent"], "context_window": "abc"}}, workspace)

    data["agent"]["shell"] = "cmd"
    assert config_from_config_json(data, workspace).agent_shell == "cmd"

    data["wecom"].pop("allow_from")
    assert config_from_config_json(data, workspace).wecom_allow_from == ""

    with pytest.raises(SystemExit) as excinfo:
        config_from_config_json({"provider": {"api_key": "x"}}, workspace)
    message = str(excinfo.value)
    assert "provider.model" in message and "wecom.bot_id" in message


def test_allow_from_matching():
    assert wecom_allow_match("*", "anyone")
    assert not wecom_allow_match("", "anyone")


def test_media_ref_validates_kind():
    with pytest.raises(ValidationError):
        MediaRef(kind="video", path="p", filename="f")
    assert wecom_allow_match("u1,u2", "u1")
    assert not wecom_allow_match("u1,u2", "u3")


# ---------------------------------------------------------------------------
# 企业微信桥接
# ---------------------------------------------------------------------------


def test_bridge_builds_official_sdk_client(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))

    assert isinstance(bridge.sdk, WSClient)
    options = bridge.sdk._options
    assert options.heartbeat_interval == 30000
    assert options.reconnect_interval == 5000
    assert options.max_reconnect_attempts == -1
    assert options.ws_url == "wss://example.invalid"

    events = (
        "message.text",
        "message.mixed",
        "message.voice",
        "message.image",
        "message.file",
        "event.enter_chat",
        "event.disconnected_event",
        "connected",
        "authenticated",
        "disconnected",
        "reconnecting",
        "error",
    )
    assert all(bridge.sdk.listeners(event) for event in events)


def test_sdk_reply_signatures():
    signature = inspect.signature(WSClient.reply_stream)
    assert list(signature.parameters)[:4] == ["self", "frame", "stream_id", "content"]
    assert signature.parameters["finish"].default is False

    welcome = inspect.signature(WSClient.reply_welcome)
    assert list(welcome.parameters)[:3] == ["self", "frame", "body"]

    assert inspect.iscoroutinefunction(WSClient.connect)
    assert not inspect.iscoroutinefunction(WSClient.disconnect)


def test_progress_merges_until_previous_ack(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.PROGRESS_MIN_INTERVAL = 0.0
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", 0.0)
    sent = []
    gate = asyncio.Event()

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        await gate.wait()
        sent.append((stream_id, content))

    async def scenario():
        bridge.sdk.reply_stream = fake_reply_stream
        bridge._progress(session, "第一次进度")
        await asyncio.sleep(0.01)
        bridge._progress(session, "第二次进度（合并待发）")
        assert sent == []  # 上一条还没回执
        gate.set()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert sent == [("stream_1", "第一次进度"), ("stream_1", "第二次进度（合并待发）")]


def test_answer_delta_accumulates_and_microbatches(tmp_path):
    """answer_delta 首块立即发、后续按微批间隔累积全量替换（防闪屏）；答案开始后阶段进度不覆盖。"""
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.PROGRESS_MIN_INTERVAL = 5.0  # 故意保留阶段进度节流：answer_delta 必须绕过它
    bridge.ANSWER_FLUSH_INTERVAL = 0.15  # 测试里缩短微批窗口
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", 0.0)
    sent = []
    gate = asyncio.Event()

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        await gate.wait()
        sent.append((stream_id, content, finish))

    async def scenario():
        bridge.sdk.reply_stream = fake_reply_stream
        bridge.sessions["m1"] = session
        # 首个 delta：立即发（从"思考中"切到答案）
        await bridge._on_agent_progress(
            type("P", (), {"msgid": "m1", "event": {"phase": "answer_delta", "delta": "你"}})()
        )
        assert sent == []  # 在途未回执
        gate.set()
        await asyncio.sleep(0.05)
        assert sent == [("stream_1", "你", False)]

        # 后续两个 delta：不逐块刷，等微批窗口到点后一次性全量替换成累积文本
        gate.clear()
        await bridge._on_agent_progress(
            type("P", (), {"msgid": "m1", "event": {"phase": "answer_delta", "delta": "好"}})()
        )
        await bridge._on_agent_progress(
            type("P", (), {"msgid": "m1", "event": {"phase": "answer_delta", "delta": "呀"}})()
        )
        await asyncio.sleep(0.05)
        assert sent == [("stream_1", "你", False)]  # 窗口内不新增发送 → 不闪屏
        gate.set()
        await asyncio.sleep(0.2)  # 等微批窗口 + 回执
        assert sent[-1] == ("stream_1", "你好呀", False)
        assert session.answer_buffer == "你好呀"
        assert session.answer_started is True

        # 答案开始后的阶段进度不覆盖气泡
        before = len(sent)
        await bridge._on_agent_progress(type("P", (), {"msgid": "m1", "event": {"phase": "running_tool", "turn": 2}})())
        await asyncio.sleep(0.05)
        assert len(sent) == before

    asyncio.run(scenario())


def test_answer_delta_redacts_secrets_across_buffer(tmp_path):
    """逐块答案整段 redact，避免 secret 被 chunk 切开后漏脱敏。"""
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.ANSWER_FLUSH_INTERVAL = 0.1
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", 0.0)
    sent = []
    gate = asyncio.Event()

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        await gate.wait()
        sent.append(content)

    async def scenario():
        bridge.sdk.reply_stream = fake_reply_stream
        # 一个典型 secret 拆两块："sk-" + "abcdefgh"
        bridge._on_answer_delta(session, "key=sk-")
        bridge._on_answer_delta(session, "abcdefgh")
        gate.set()
        await asyncio.sleep(0.25)  # 等微批窗口到点刷出累积整段
        # 补发在途完成后应看到脱敏后的整段
        assert sent[-1] != "key=sk-abcdefgh"

    asyncio.run(scenario())


def test_answer_flush_cancelled_on_finish_no_tail_loss(tmp_path):
    """finish 前取消微批定时任务，最终完整文本（含尾部）仍送达，且无 finish=False 冒出。"""
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.ANSWER_FLUSH_INTERVAL = 0.5  # 长窗口：finish 时微批任务必定未触发
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", bridge._now())
    sent = []

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        sent.append((stream_id, content, finish))

    async def scenario():
        bridge.sdk.reply_stream = fake_reply_stream
        bridge.sessions["m1"] = session
        # 首块立即发；第二块排入微批定时任务（0.5s 后才触发）
        bridge._on_answer_delta(session, "开头")
        bridge._on_answer_delta(session, "未刷新的尾部")
        await asyncio.sleep(0.05)
        assert session.answer_flush_task is not None
        # 最终完整答案抵达：drain 取消微批任务，发完整文本 finish=True
        await bridge._on_agent_result(type("P", (), {"msgid": "m1", "text": "开头未刷新的尾部（完整）"})())
        await asyncio.sleep(0.6)  # 跨过原微批触发点，确认没有多余的 finish=False 冒出
        assert sent[-1][1] == "开头未刷新的尾部（完整）" and sent[-1][2] is True
        assert all(f is True for _, _, f in sent[1:])  # 首块后没有残留 finish=False

    asyncio.run(scenario())


def test_stream_rotation_closes_old_id_and_renews(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))
    clock = {"now": 100.0}
    bridge._now = lambda: clock["now"]
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", clock["now"])
    sent = []

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        sent.append((stream_id, content, finish))

    async def scenario():
        bridge.sdk.reply_stream = fake_reply_stream
        assert await bridge._rotate_if_due(session) is False
        clock["now"] += bridge.STREAM_TTL + 1
        assert await bridge._rotate_if_due(session) is True
        renewed = session.stream_id
        clock["now"] += bridge.STREAM_TTL + 1
        assert await bridge._rotate_if_due(session) is True
        return renewed

    renewed = asyncio.run(scenario())

    assert session.switches == 2
    assert renewed != "stream_1"
    assert [item[2] for item in sent] == [True, True]
    assert sent[0][0] == "stream_1" and sent[1][0] == renewed
    assert "任务仍在继续" in sent[0][1]


def test_long_task_rotates_stream_and_delivers_result(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    bridge = WeComBridge(cfg, bus=bus)
    TaskRunner(cfg, bus)
    bridge.STREAM_REFRESH_INTERVAL = 0.02
    bridge.STREAM_TTL = 0.02
    bridge.PROGRESS_MIN_INTERVAL = 0.0
    sent = []

    async def fake_reply_stream(frame, stream_id, content, finish=False, **kwargs):
        sent.append((stream_id, content, finish))

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        if on_progress:
            on_progress({"phase": "running_tool", "turn": 1, "description": "跑长任务", "command": "sleep 100"})
        await asyncio.sleep(0.15)
        return "任务完成"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)
    bridge.sdk.reply_stream = fake_reply_stream
    frame = {
        "body": {"msgid": "m1", "chattype": "single", "msgtype": "text", "text": {"content": "做个长任务"}},
        "headers": {"req_id": "r"},
    }

    async def scenario():
        await bridge._on_message(frame)
        await bus.drain()

    asyncio.run(scenario())

    closes = [item for item in sent if item[2]]
    assert len(closes) >= 2, "长任务应至少切换一次 stream"
    assert closes[-1][1] == "任务完成"
    assert sent[-1][2] is True, "最终结果之后不应再有进度帧"
    progress_frames = [item for item in sent if not item[2]]
    assert any("执行命令" in item[1] and "sleep 100" in item[1] for item in progress_frames)
    assert any("仍在执行中（第 1 步" in item[1] for item in progress_frames)


def test_task_timeout_is_optional(tmp_path, monkeypatch):
    async def slow_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        await asyncio.sleep(0.2)
        return "跑完了"

    monkeypatch.setattr(runner_mod, "run_agent", slow_agent)

    def run_once(timeout):
        async def scenario():
            cfg = make_cfg(tmp_path, wecom_task_timeout=timeout)
            bus = MessageBus()
            TaskRunner(cfg, bus)
            results = []
            bus.on("agent.result", lambda payload: results.append(payload.text))
            bus.emit("im.message", InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"))
            await bus.drain()
            return results

        return asyncio.run(scenario())

    assert run_once(0) == ["跑完了"]  # 0 = 不限时
    assert run_once(0.05) == ["任务超过最长执行时间，已终止。"]


def test_runner_wraps_agent_exception(tmp_path, monkeypatch):
    async def boom_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(runner_mod, "run_agent", boom_agent)

    async def scenario():
        cfg = make_cfg(tmp_path)
        bus = MessageBus()
        TaskRunner(cfg, bus)
        results = []
        bus.on("agent.result", lambda payload: results.append(payload.text))
        bus.emit("im.message", InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"))
        await bus.drain()
        return results

    assert asyncio.run(scenario()) == ["任务执行异常：RuntimeError: boom"]


def test_bus_delivers_events_to_async_handlers():
    bus = MessageBus()
    seen = []

    async def handler(payload):
        await asyncio.sleep(0)
        seen.append(payload)

    def boom(payload):
        raise RuntimeError("handler 失败")

    async def scenario():
        bus.on("demo", handler)
        bus.on("demo", boom)
        bus.emit("demo", 1)
        await bus.drain()
        bus.off("demo", handler)
        bus.emit("demo", 2)
        await bus.drain()
        once_seen = []
        bus.once("once", lambda payload: once_seen.append(payload))
        bus.emit("once", 3)
        bus.emit("once", 4)
        await bus.drain()
        assert once_seen == [3]

    asyncio.run(scenario())

    assert seen == [1]


def test_format_progress_waiting_model_shows_what_was_reported():
    started = time.monotonic()
    first = format_progress({"phase": "waiting_model", "turn": 1}, started)
    assert "已提交任务，等待模型给出第一步" in first

    event = {
        "phase": "waiting_model",
        "turn": 3,
        "input_tokens": 25600,
        "cached_tokens": 8000,
        "output_tokens": 3000,
        "description": "检查 CI 日志",
        "command": "git log --oneline -3",
        "output": "d704e98 新增 CI",
    }
    text = format_progress(event, started)
    assert "tokens: 输入 2.56 万，缓存 0.80 万，输出 0.30 万" in text
    assert "已回报：`git log --oneline -3`（检查 CI 日志）" in text
    assert "回报内容：d704e98 新增 CI" in text
    assert "等待模型根据上一步结果决定下一步" in text

    event["thinking"] = "先看最近提交再对照 CI 日志"
    text = format_progress(event, started)
    assert "思考：先看最近提交再对照 CI 日志" in text
    assert "已回报：`git log --oneline -3`" in text  # 回报仍保留


def test_format_progress_prefers_thinking_over_command():
    event = {
        "phase": "running_tool",
        "turn": 2,
        "description": "修正字段引用并重新回测",
        "command": "python bt2.py --recheck",
        "thinking": "字段名是 vol1455 不是 ofi_denom，先改脚本再跑一遍回测",
    }
    text = format_progress(event, time.monotonic())
    assert "思考：" in text and "vol1455" in text
    assert "命令：" not in text  # 有思考链时优先展示思考，不刷完整命令
    assert "修正字段引用并重新回测" in text


def test_format_progress_renders_and_redacts():
    event = {
        "phase": "tool_done",
        "turn": 3,
        "description": "检查配置",
        "command": "curl -H 'token=abc123' https://x/sk-abcdefgh12345678",
        "output": "line1\nline2 " + "y" * 100,
    }

    text = format_progress(event, time.monotonic())

    assert "仍在执行中（第 3 步" in text
    assert "命令执行完成" in text
    assert "检查配置" in text
    assert "sk-abcdefgh12345678" not in text and "abc123" not in text
    assert "最近输出" in text and "line1 line2" in text
    assert len(text) <= 1500


def test_reply_retries_after_reconnect(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))
    calls = []

    class FakeSdk:
        def __init__(self):
            self.fail = True

        @property
        def is_connected(self):
            return True

        async def reply_stream(self, frame, stream_id, content, finish=False):
            calls.append(finish)
            if self.fail:
                raise RuntimeError("WebSocket not connected, unable to send data")

    fake = FakeSdk()
    bridge.sdk = fake

    async def scenario():
        async def heal():
            await asyncio.sleep(0.1)
            fake.fail = False

        asyncio.create_task(heal())
        ok = await bridge._reply({"headers": {"req_id": "r"}}, "结果", "s", True, retry=1)
        fake.fail = True
        single = await bridge._reply({"headers": {"req_id": "r"}}, "x", "s2", True)
        return ok, single

    ok, single = asyncio.run(scenario())

    assert ok and not single and calls == [True, True, True]


def test_reply_timeout_never_hangs(tmp_path):
    """SDK 发送卡住（半开连接）时必须靠自己的超时返回，不能把整个回复流程拖死。"""
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.SEND_TIMEOUT = 0.05
    bridge.SEND_FAILURES_BEFORE_RECOVER = 99  # 本用例只验证超时返回
    calls = []

    class HangingSdk:
        """is_connected 仍是 True：半开连接在 SDK 眼里完全正常，这正是会静默卡死的情形。"""

        is_connected = True

        async def reply_stream(self, frame, stream_id, content, finish=False):
            calls.append(finish)
            await asyncio.sleep(10)

    bridge.sdk = HangingSdk()

    async def scenario():
        started = time.monotonic()
        ok = await bridge._reply({"headers": {"req_id": "r"}}, "结果", "s1", True, retry=1)
        return ok, time.monotonic() - started

    ok, elapsed = asyncio.run(scenario())

    assert ok is False
    assert len(calls) == 2
    assert elapsed < 5, "两次 50ms 超时不该真的等到 20s×2"


def test_progress_timeout_schedules_connection_recovery(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))
    bridge.SEND_TIMEOUT = 0.05
    bridge.PROGRESS_MIN_INTERVAL = 0.0
    bridge.SEND_FAILURES_BEFORE_RECOVER = 1
    calls = []

    async def hanging(frame, stream_id, content, finish=False):
        await asyncio.sleep(10)

    async def fake_connect():
        calls.append("connect")

    bridge.sdk.reply_stream = hanging
    bridge.sdk.disconnect = lambda: calls.append("disconnect")
    bridge.sdk.connect = fake_connect
    session = StreamSession({"headers": {"req_id": "r"}}, "stream_1", 0.0)

    async def scenario():
        bridge._progress(session, "进度")
        await asyncio.sleep(0.2)
        task = bridge._recover_task
        assert task is not None
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

    asyncio.run(scenario())

    assert calls == ["disconnect", "connect"]


def test_final_result_falls_back_to_new_stream(tmp_path, monkeypatch):
    """最终帧在旧 stream 上一直失败时，换新 stream id 再发一次，结果不能丢。"""
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    bridge = WeComBridge(cfg, bus=bus)
    TaskRunner(cfg, bus)
    bridge.SEND_FAILURES_BEFORE_RECOVER = 99
    sent = []
    first = {}

    class PickySdk:
        is_connected = True

        async def reply_stream(self, frame, stream_id, content, finish=False):
            first.setdefault("id", stream_id)
            if finish and stream_id == first["id"]:
                raise RuntimeError("Reply ack error: errcode=40001, errmsg=invalid stream")
            sent.append((stream_id, content, finish))

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        return "最终结果"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)
    bridge.sdk = PickySdk()
    frame = {
        "body": {"msgid": "m9", "chattype": "single", "msgtype": "text", "text": {"content": "任务"}},
        "headers": {"req_id": "r"},
    }

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    async def scenario():
        await bridge._on_message(frame)
        await bus.drain()

    asyncio.run(scenario())

    finals = [item for item in sent if item[2]]
    assert finals, "最终结果必须送达"
    assert finals[-1][1] == "最终结果"
    assert finals[-1][0] != first["id"], "旧 stream 作废后应换新 id"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_help_does_not_require_env(monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["vxbot", "--help"])

    cli_main()

    output = capsys.readouterr().out
    assert "用法" in output and "--once" in output


def test_main_accepts_serve_alias(tmp_path, monkeypatch):
    """0.3.0 起 serve 可省略，但保留兼容别名：vxbot serve 等价于 vxbot 常驻。"""
    # state_dir 用 tmp_path 绝对路径并隔离 CWD，避免 setup_logging 在仓库根建 ws/logs（issue #36）
    monkeypatch.chdir(tmp_path)
    ran = []
    monkeypatch.setattr(sys, "argv", ["vxbot", "serve"])
    monkeypatch.setattr(cli_mod, "read_config_json", lambda path: {})
    monkeypatch.setattr(cli_mod, "load_config", lambda: make_cfg(tmp_path))
    monkeypatch.setattr(cli_mod, "serve", lambda cfg: "service-coroutine")
    monkeypatch.setattr(cli_mod, "_run_service", lambda coro: ran.append(coro))

    cli_mod.main()

    assert ran == ["service-coroutine"]


def test_main_rejects_stray_task_without_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["vxbot", "顺便跑个任务"])
    monkeypatch.setattr(cli_mod, "read_config_json", lambda path: {})
    monkeypatch.setattr(cli_mod, "load_config", lambda: make_cfg(tmp_path))

    with pytest.raises(SystemExit, match="常驻模式不接受任务参数"):
        cli_mod.main()


def test_main_dispatches_init_flags_to_cmd_init(monkeypatch):
    """init 的 --config/--force/-h 必须进 cmd_init，不能被顶层 -h 拦截吞掉。"""
    captured = {}

    def fake_cmd_init(argv):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr(wizard, "cmd_init", fake_cmd_init)

    monkeypatch.setattr(sys, "argv", ["vxbot", "init", "--workspace", "ws", "--config", "xiaoming.json", "--force"])
    with pytest.raises(SystemExit):
        cli_mod.main()
    assert captured["argv"] == ["--workspace", "ws", "--config", "xiaoming.json", "--force"]

    monkeypatch.setattr(sys, "argv", ["vxbot", "init", "-h"])
    with pytest.raises(SystemExit):
        cli_mod.main()
    assert captured["argv"] == ["-h"]  # 顶层 USAGE 不再吞掉 init 帮助


def test_run_service_exits_on_first_sigint(monkeypatch):
    events = []
    monkeypatch.setattr(os, "_exit", lambda code: events.append(("exit", code)))

    # 不依赖真实 OS 信号：线程里 raise_signal 在 Linux 上不会中断主线程，CI 会永久挂住。
    # 直接在主线程往事件循环注入 KeyboardInterrupt，覆盖相同的清理路径。
    real_new_event_loop = asyncio.new_event_loop

    def raise_interrupt():
        raise KeyboardInterrupt

    def interruptible_loop():
        loop = real_new_event_loop()
        loop.call_later(0.05, raise_interrupt)
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", interruptible_loop)

    async def fake_serve():
        try:
            await asyncio.Event().wait()
        finally:
            events.append("finally")

    try:
        _run_service(fake_serve())
    except KeyboardInterrupt:
        pass

    assert events[-1] == ("exit", 0)
    assert events.count("finally") == 1


# ---------------------------------------------------------------------------
# OpenAPI Token 缓存与刷新
# ---------------------------------------------------------------------------


class FakeHttpResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def test_token_cache_roundtrip(tmp_path):
    cache = tmp_path / "wecom_token.json"
    first = token_mod.WeComTokenManager("bot1", "sec", cache)
    first._save_cache("tk", 3600)

    assert json.loads(cache.read_text(encoding="utf-8"))["access_token"] == "tk"
    assert first._expires_at > time.time()
    assert token_mod.WeComTokenManager("bot1", "sec", cache)._token == "tk"


def test_token_cache_is_ignored_for_other_bot(tmp_path):
    cache = tmp_path / "wecom_token.json"
    token_mod.WeComTokenManager("bot1", "sec", cache)._save_cache("tk", 3600)

    assert token_mod.WeComTokenManager("bot2", "sec", cache)._token == ""


def test_token_get_reuses_cached_value(tmp_path):
    manager = token_mod.WeComTokenManager("bot1", "sec", tmp_path / "wecom_token.json")
    manager._token = "cached"
    manager._expires_at = time.time() + 600
    fetched = []
    manager._fetch = lambda: fetched.append(True) or "fresh"

    assert asyncio.run(manager.get()) == "cached"
    assert fetched == []


def test_token_get_refreshes_expired_value(tmp_path, monkeypatch):
    cache = tmp_path / "wecom_token.json"
    manager = token_mod.WeComTokenManager("bot1", "sec", cache)
    monkeypatch.setattr(
        token_mod.urllib.request,
        "urlopen",
        lambda request, timeout=15: FakeHttpResponse({"errcode": 0, "access_token": "tk2", "expires_in": 7200}),
    )

    assert asyncio.run(manager.get(force=True)) == "tk2"
    assert json.loads(cache.read_text(encoding="utf-8"))["access_token"] == "tk2"


def test_token_fetch_rejects_error_payload(tmp_path, monkeypatch):
    manager = token_mod.WeComTokenManager("bot1", "sec", tmp_path / "wecom_token.json")
    monkeypatch.setattr(
        token_mod.urllib.request,
        "urlopen",
        lambda request, timeout=15: FakeHttpResponse({"errcode": 40001, "errmsg": "invalid secret"}),
    )

    with pytest.raises(RuntimeError, match="errcode=40001"):
        manager._fetch()


def test_token_fetch_wraps_network_error(tmp_path, monkeypatch):
    manager = token_mod.WeComTokenManager("bot1", "sec", tmp_path / "wecom_token.json")

    def boom(request, timeout=15):
        raise OSError("network unreachable")

    monkeypatch.setattr(token_mod.urllib.request, "urlopen", boom)

    with pytest.raises(RuntimeError, match="请求失败"):
        manager._fetch()


# ---------------------------------------------------------------------------
# init 向导
# ---------------------------------------------------------------------------


def test_choose_model():
    models = ["fast", "gpt-4o-mini", "deepseek-chat"]

    assert wizard.choose_model(models, "2") == "gpt-4o-mini"
    assert wizard.choose_model(models, "deepseek-chat") == "deepseek-chat"
    with pytest.raises(ValueError):
        wizard.choose_model(models, "99")


def test_wecom_scan_bind(monkeypatch):
    calls = []
    poll_responses = [
        {"data": {"status": "init"}},
        {"data": {"status": "waiting"}},
        {"data": {"status": "success", "bot_info": {"botid": "wwBOT", "secret": "sec9"}}},
    ]
    state = {"index": 0}

    def fake_http(url):
        calls.append(url)
        if "generate" in url:
            return {"data": {"scode": "SC1", "auth_url": "https://work.weixin.qq.com/ai/qc/c?s=SC1"}}
        response = poll_responses[min(state["index"], len(poll_responses) - 1)]
        state["index"] += 1
        return response

    monkeypatch.setattr(wizard, "http_get_json", fake_http)
    monkeypatch.setattr(wizard.time, "sleep", lambda seconds: None)

    bot_id, secret = wizard.wecom_scan_bind()

    assert (bot_id, secret) == ("wwBOT", "sec9")
    assert len(calls) == 4


def test_render_qr():
    qr = wizard.render_qr("https://work.weixin.qq.com/ai/qc/c?s=SC1")

    assert "█" in qr and len(qr) > 100


def test_wait_admin_uses_enter_chat_event():
    async def scenario():
        queue = asyncio.Queue()
        queue.put_nowait(("enter", {"from": {"userid": "admin1"}, "chattype": "single"}))
        return await wizard._wait_admin(queue, 5)

    assert asyncio.run(scenario()) == ("admin1", "admin1")


def test_wait_code_rejects_wrong_reply():
    async def scenario():
        queue = asyncio.Queue()
        sent = []

        class FakeWS:
            async def send_message(self, target, body):
                sent.append(body["markdown"]["content"])

        queue.put_nowait(
            ("text", {"from": {"userid": "a"}, "chattype": "single", "msgtype": "text", "text": {"content": "你好"}})
        )
        queue.put_nowait(
            ("text", {"from": {"userid": "a"}, "chattype": "single", "msgtype": "text", "text": {"content": "AB12CD"}})
        )
        await wizard._wait_code(FakeWS(), queue, "AB12CD", "a", 5)
        return sent

    assert asyncio.run(scenario()) == ["验证码不正确，请重新输入。"]


def test_safe_send_swallows_errors():
    class Boom:
        async def send_message(self, target, body):
            raise RuntimeError("Reply ack error: errcode=40008, errmsg=invalid message type")

    received = []

    class Fine:
        async def send_message(self, target, body):
            received.append(body)

    async def scenario():
        return await wizard._safe_send(Boom(), "t", "x"), await wizard._safe_send(Fine(), "t", "y")

    failed, ok = asyncio.run(scenario())

    assert failed is False and ok is True
    assert received[0]["msgtype"] == "markdown"
    assert received[0]["markdown"]["content"] == "y"


def test_setup_session_survives_send_failure(monkeypatch):
    sent = []
    instances = []
    options_seen = []

    class FakeWS:
        def __init__(self, options):
            self.handlers = {}
            options_seen.append(options)
            instances.append(self)

        def on(self, name, handler):
            self.handlers[name] = handler

        async def connect(self):
            self.handlers["event.enter_chat"]({"body": {"from": {"userid": "adminX"}, "chattype": "single"}})
            return self

        async def send_message(self, target, body):
            sent.append(body)
            if len(sent) == 1:
                self.handlers["message.text"](
                    {
                        "body": {
                            "from": {"userid": "adminX"},
                            "chattype": "single",
                            "msgtype": "text",
                            "text": {"content": "AABBCC"},
                        }
                    }
                )
            raise RuntimeError("Reply ack error: errcode=40008, errmsg=invalid message type")

        def disconnect(self):
            pass

        @property
        def is_connected(self):
            return True

    asked = []

    async def fake_ask(message, default="", required=False):
        asked.append((message, default))
        return default

    monkeypatch.setattr(wizard, "WSClient", FakeWS)
    monkeypatch.setattr(wizard, "WSClientOptions", lambda **kwargs: kwargs)
    monkeypatch.setattr(wizard.secrets, "token_hex", lambda n: "aabbcc")
    monkeypatch.setattr(wizard, "_ask_text_async", fake_ask)

    info = asyncio.run(wizard.wecom_setup_session("wwX", "secX"))

    assert info == {"admin_userid": "adminX", "allow_from": "adminX", "bot_name": "vxbot"}
    assert len(sent) == 2 and sent[0]["msgtype"] == "markdown"
    assert {"message.text", "event.enter_chat", "error"} <= set(instances[0].handlers)
    assert "logger" in options_seen[0]  # SDK 日志走 vxbot sdk_logger（噪音过滤生效）
    assert [item[1] for item in asked] == ["vxbot", "adminX"]


def test_ensure_connected_reports_clear_errors():
    class RaiseWS:
        async def connect(self):
            raise TimeoutError("timed out during opening handshake")

        def disconnect(self):
            pass

    class DownWS:
        async def connect(self):
            return self

        def disconnect(self):
            pass

        @property
        def is_connected(self):
            return False

    async def scenario():
        try:
            await wizard._ensure_connected(RaiseWS())
        except RuntimeError as exc:
            first = "连接企业微信长连接失败" in str(exc) and "timed out" in str(exc)
        else:
            first = False
        try:
            await wizard._ensure_connected(DownWS())
        except RuntimeError as exc:
            second = "多次重试后仍未连上" in str(exc)
        else:
            second = False
        return first, second

    assert asyncio.run(scenario()) == (True, True)


def test_select_model_retries_after_auth_error(monkeypatch):
    class FakeAuthError(Exception):
        status_code = 401

    calls = []

    def fake_list(api_key, base_url):
        calls.append(api_key)
        if api_key != "good-key":
            raise FakeAuthError("Error code: 401 - invalid API key")
        return ["m1", "m2"]

    keys = ["good-key"]
    monkeypatch.setattr(wizard, "list_provider_models", fake_list)
    monkeypatch.setattr(wizard, "_ask_text", lambda message, default="", secret=False, required=False: keys.pop(0))
    monkeypatch.setattr(wizard, "_ask_select", lambda message, choices: "1")

    api_key, model = wizard.select_model_interactive("bad-key", "https://api.x/v1")

    assert (api_key, model) == ("good-key", "m1")
    assert calls == ["bad-key", "good-key"]


def test_select_model_falls_back_to_manual_input(monkeypatch):
    def fake_list(api_key, base_url):
        raise ConnectionError("connection refused")

    monkeypatch.setattr(wizard, "list_provider_models", fake_list)
    monkeypatch.setattr(wizard, "_ask_text", lambda message, default="", secret=False, required=False: "fast")

    assert wizard.select_model_interactive("k", None) == ("k", "fast")


def test_ask_text_repeats_on_empty_input(monkeypatch):
    class Boom:
        def text(self, *args, **kwargs):
            raise RuntimeError("no interactive prompt")

        def password(self, *args, **kwargs):
            raise RuntimeError("no interactive prompt")

    answers = ["", "fast"]
    monkeypatch.setattr(wizard, "questionary", Boom())
    monkeypatch.setattr(builtins, "input", lambda prompt="": answers.pop(0))

    assert wizard._ask_text("模型名：", required=True) == "fast"
    assert answers == []


# ---------------------------------------------------------------------------
# 多媒体收发（GitHub #1）：入站媒体落盘与视觉上下文
# ---------------------------------------------------------------------------


def test_sanitize_filename_strips_path_components():
    assert bridge_mod.sanitize_filename("..\\evil.sh") == "evil.sh"
    assert bridge_mod.sanitize_filename("../../etc/passwd") == "passwd"
    assert bridge_mod.sanitize_filename("") == "media"
    assert bridge_mod.sanitize_filename("..") == "media"


def test_media_message_downloads_and_attaches(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    bridge = WeComBridge(cfg, bus=bus)
    TaskRunner(cfg, bus)
    captured = []

    async def fake_download(url, aes_key=None):
        assert aes_key == "k1"
        return (b"\x89PNGdata", "photo.png")

    bridge.sdk.download_file = fake_download

    async def fake_reply(frame, stream_id, content, finish=False, **kwargs):
        return True

    bridge.sdk.reply_stream = fake_reply

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        captured.append((task, list(attachments or [])))
        return "看完"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)
    frame = {
        "body": {
            "msgid": "m2",
            "chattype": "single",
            "msgtype": "image",
            "image": {"url": "https://x/img", "aes_key": "k1"},
        },
        "headers": {"req_id": "r"},
    }

    async def scenario():
        await bridge._on_message(frame)
        await bus.drain()

    asyncio.run(scenario())

    task, attachments = captured[0]
    assert len(attachments) == 1
    ref = attachments[0]
    assert ref.kind == "image" and ref.filename == "photo.png" and ref.mime == "image/png"
    assert Path(ref.path).read_bytes() == b"\x89PNGdata"
    assert "附件（共 1 个" in task and ref.path in task


def test_oversized_media_is_skipped_with_text_notice(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    bridge = WeComBridge(cfg, bus=bus)
    sent = []

    async def fake_download(url, aes_key=None):
        return (b"x" * (bridge_mod.MAX_MEDIA_BYTES + 1), "big.bin")

    async def fake_reply(frame, stream_id, content, finish=False, **kwargs):
        sent.append(content)

    bridge.sdk.download_file = fake_download
    bridge.sdk.reply_stream = fake_reply
    frame = {
        "body": {"msgid": "m3", "chattype": "single", "msgtype": "file", "file": {"url": "https://x/f", "aes_key": ""}},
        "headers": {"req_id": "r"},
    }

    async def scenario():
        await bridge._on_message(frame)

    asyncio.run(scenario())

    assert any("媒体下载失败或超过大小限制" in content for content in sent)


def test_image_attachment_becomes_vision_content(tmp_path):
    img = tmp_path / "photo.png"
    img.write_bytes(b"\x89PNG-fake")
    ref = MediaRef(kind="image", path=str(img), filename="photo.png", mime="image/png", size=8)
    script = ScriptModel([model_reply("看过了")])

    result = asyncio.run(agent_core.run_agent("看图", make_cfg(tmp_path), attachments=[ref], model=script.model))

    assert result.startswith("看过了")
    user_parts = [
        p
        for m in script.calls[0]
        for p in getattr(m, "parts", [])
        if isinstance(p, UserPromptPart) and "[memory-index]" not in str(p.content)
    ]
    task_user = next(iter(user_parts))
    assert isinstance(task_user.content, list)
    image_part = next(p for p in task_user.content if isinstance(p, BinaryContent))
    assert image_part.media_type == "image/png"
    assert image_part.data == b"\x89PNG-fake"


def test_file_attachment_stays_text(tmp_path):
    doc = tmp_path / "report.pdf"
    doc.write_bytes(b"%PDF-fake")
    ref = MediaRef(kind="file", path=str(doc), filename="report.pdf", mime="application/pdf", size=9)
    script = ScriptModel([model_reply("读完了")])

    asyncio.run(agent_core.run_agent("读文档", make_cfg(tmp_path), attachments=[ref], model=script.model))

    first_user = next(p for m in script.calls[0] for p in getattr(m, "parts", []) if isinstance(p, UserPromptPart))
    assert isinstance(first_user.content, str)  # 文件附件只以路径文本进对话


def test_extract_media_items_handles_mixed_and_missing_url():
    assert bridge_mod.extract_media_items({"msgtype": "image", "image": {}}) == []
    body = {
        "msgtype": "mixed",
        "mixed": {
            "msg_item": [
                {"msgtype": "text", "text": {"content": "看这个"}},
                {"msgtype": "image", "image": {"url": "https://x/1", "aes_key": "a"}},
                {"msgtype": "file", "file": {"url": "https://x/2", "aes_key": "b", "file_name": "a.txt"}},
            ]
        },
    }
    items = bridge_mod.extract_media_items(body)
    assert [item["kind"] for item in items] == ["image", "file"]
    assert items[1]["filename"] == "a.txt"


def test_media_download_failure_skips_item_but_keeps_text(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    bridge = WeComBridge(cfg, bus=bus)
    TaskRunner(cfg, bus)
    captured = []

    async def fake_download(url, aes_key=None):
        raise RuntimeError("下载挂了")

    async def fake_reply(frame, stream_id, content, finish=False, **kwargs):
        return True

    bridge.sdk.download_file = fake_download
    bridge.sdk.reply_stream = fake_reply

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        captured.append((task, list(attachments or [])))
        return "ok"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)
    frame = {
        "body": {
            "msgid": "m4",
            "chattype": "single",
            "msgtype": "mixed",
            "mixed": {
                "msg_item": [
                    {"msgtype": "text", "text": {"content": "处理一下"}},
                    {"msgtype": "image", "image": {"url": "https://x/1", "aes_key": "a"}},
                ]
            },
        },
        "headers": {"req_id": "r"},
    }

    async def scenario():
        await bridge._on_message(frame)
        await bus.drain()

    asyncio.run(scenario())

    task, attachments = captured[0]
    assert attachments == []
    assert "附件" not in task and "处理一下" in task


def test_unparseable_message_receives_notice(tmp_path):
    bridge = WeComBridge(make_cfg(tmp_path))
    sent = []

    async def fake_reply(frame, stream_id, content, finish=False, **kwargs):
        sent.append(content)

    bridge.sdk.reply_stream = fake_reply
    frame = {
        "body": {"msgid": "m5", "chattype": "single", "msgtype": "text", "text": {}},
        "headers": {"req_id": "r"},
    }

    async def scenario():
        await bridge._on_message(frame)

    asyncio.run(scenario())

    assert any("目前只支持文本、图片或文件消息" in content for content in sent)


# ---------------------------------------------------------------------------
# 会话并发语义：同会话 steer 并入，不同会话并行
# ---------------------------------------------------------------------------


def test_second_message_in_same_chat_steers_running_task(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    TaskRunner(cfg, bus)
    results = {}
    bus.on("agent.result", lambda payload: results.setdefault(payload.msgid, payload.text))

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        deadline = time.time() + 2.0
        while time.time() < deadline:
            extra = steer.drain()
            if extra:
                return f"收到补充：{extra}"
            await asyncio.sleep(0.01)
        return "超时没收到"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        bus.emit("im.message", InboundMessage(chat="c1", user="u", text="任务A", task="任务A", msgid="m1"))
        await asyncio.sleep(0.05)
        bus.emit("im.message", InboundMessage(chat="c1", user="u", text="补充B", task="补充B", msgid="m2"))
        await bus.drain()

    asyncio.run(scenario())

    assert results["m2"] == runner_mod.STEER_NOTICE
    assert "收到补充" in results["m1"] and "补充B" in results["m1"]


def test_different_chats_run_in_parallel(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, wecom_max_concurrency=2)
    bus = MessageBus()
    TaskRunner(cfg, bus)
    timeline = []

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        timeline.append(("start", task))
        await asyncio.sleep(0.15)
        timeline.append(("end", task))
        return task

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        bus.emit("im.message", InboundMessage(chat="a", user="u", text="A", task="A", msgid="ma"))
        bus.emit("im.message", InboundMessage(chat="b", user="u", text="B", task="B", msgid="mb"))
        await bus.drain()

    asyncio.run(scenario())

    assert [item[0] for item in timeline] == ["start", "start", "end", "end"]
    assert {item[1] for item in timeline[:2]} == {"A", "B"}


def test_steer_user_content_includes_media_reference(tmp_path):
    ref = MediaRef(kind="file", path=str(tmp_path / "a.pdf"), filename="a.pdf", mime="application/pdf", size=1)
    msg = InboundMessage(chat="c", user="u", text="看看", task="t", msgid="m", attachments=[ref])
    text = str(agent_core.steer_user_content(msg).content)
    assert "看看" in text and "a.pdf" in text

    silent = InboundMessage(chat="c", user="u", text="", task="t", msgid="m2")
    assert "补充消息" in str(agent_core.steer_user_content(silent).content)

    ready = UserPromptPart(content="已就绪")
    assert agent_core.steer_user_content(ready) is ready  # 已是 user 消息则直通


def test_steer_drains_into_agent_conversation(tmp_path):
    steer = agent_core.Steer()
    steer.add("补充要求：输出用中文")
    script = ScriptModel([model_reply("好的")])

    asyncio.run(agent_core.run_agent("基础任务", make_cfg(tmp_path), steer=steer, model=script.model))

    history_text = "\n".join(str(m) for m in script.calls[0])
    assert "补充要求" in history_text
    assert steer.drain() == []


def test_unconsumed_steer_promotes_to_new_task(tmp_path, monkeypatch):
    """收尾 race 窗口里未被消费的补充消息：转成新任务执行，不丢消息。"""
    cfg = make_cfg(tmp_path)
    bus = MessageBus()
    TaskRunner(cfg, bus)
    results = {}
    bus.on("agent.result", lambda payload: results.setdefault(payload.msgid, payload.text))

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        if task == "任务A":
            await asyncio.sleep(0.1)  # 不消费 steer，模拟 race 窗口
            return "A完成"
        return f"新任务：{task}"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        bus.emit("im.message", InboundMessage(chat="c1", user="u", text="任务A", task="任务A", msgid="m1"))
        await asyncio.sleep(0.02)
        bus.emit("im.message", InboundMessage(chat="c1", user="u", text="补充B", task="补充B", msgid="m2"))
        await bus.drain()

    asyncio.run(scenario())

    assert results["m1"] == "A完成"
    assert results["m2"] == "新任务：补充B"
