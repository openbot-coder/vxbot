"""#9 密钥脱敏验收：三处通道 + 正则补强。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from vxbot.util import redact_secrets, truncate


def test_redact_secrets_covers_common_shapes():
    cases = [
        "sk-abcdefgh12345678",
        "Bearer eyJhbGciOiJIUzI1NiJ9.abc",
        "token=abc123",
        'api_key: "sk-live-xyz123456"',
        '"api_key": "abcd1234efgh"',
        "password: hunter2secret",
        "Authorization: Bearer abcdefgh1234",
    ]
    for raw in cases:
        out = redact_secrets(raw)
        assert "***" in out, raw
        assert "abcdefgh12345678" not in out and "hunter2secret" not in out and "abcd1234efgh" not in out


def test_redact_secrets_does_not_kill_plain_words():
    # key=value 形态一律脱敏（安全优先）；无赋值语法的普通文本保持原样
    for raw in ("normal_token_count=42", "just a normal sentence", " 결과: ok"):
        assert redact_secrets(raw) == raw


def test_truncate_spill_file_is_redacted(tmp_path):
    full = tmp_path / "out.txt"
    text = ("A" * 100) + "sk-abcdefgh12345678" + ("B" * 100)
    result = truncate(text, 50, full)
    assert "已截断" in result and "已脱敏" in result
    spilled = full.read_text(encoding="utf-8")
    assert "sk-abcdefgh12345678" not in spilled and "***" in spilled


def test_bash_tool_result_is_redacted(tmp_path, monkeypatch):
    """bash 工具回模型的结果经脱敏。"""
    from vxbot.agent.tools import shell as tools

    cfg = SimpleNamespace(
        workdir=str(tmp_path),
        bash_timeout=10,
        output_limit=8000,
        agent_shell="auto",
    )
    # 用 echo 输出密钥样式串（shell 用 resolve_shell 自动选）
    import os

    if os.name == "nt":  # pragma: no cover - Windows 分支在本机覆盖
        cmd = "echo sk-abcdefgh12345678"
    else:
        cmd = "echo sk-abcdefgh12345678"
    result = tools.run_command(cmd, cfg, tmp_path / "spill.txt")
    assert "sk-abcdefgh12345678" not in result and "***" in result


def test_wecom_final_reply_is_redacted(tmp_path):
    """企微最终结果 sent 的文本含密钥时被脱敏。"""
    from vxbot.agent.runner import AgentResult
    from vxbot.im.wecom.bridge import WeComBridge

    sent: list[str] = []

    class FakeFrame:
        pass

    class FakeSession:
        def __init__(self):
            self.watcher = None
            self.stream_id = "s1"
            self.frame = FakeFrame()

    bridge = object.__new__(WeComBridge)
    bridge.sessions = {"m1": FakeSession()}
    bridge._drain_progress = lambda session: asyncio.sleep(0)
    bridge._rotate_if_due = lambda session: asyncio.sleep(0)

    async def fake_reply(frame, content, stream_id, finish=False, retry=0):
        sent.append(content)
        return True

    bridge._reply = fake_reply
    asyncio.run(bridge._on_agent_result(AgentResult(msgid="m1", text="key sk-abcdefgh12345678")))
    assert sent and "sk-abcdefgh12345678" not in sent[0] and "***" in sent[0]
