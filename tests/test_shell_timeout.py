"""Shell 工具超时安全验收（issue #26 / 纪要 #37）：

- 超时按进程组整组终止（SIGTERM → 宽限 → SIGKILL），孙进程继承 stdout/stderr
  管道不再导致 communicate() 永久阻塞——工具调用一定能返回
- 常规命令成功/失败输出与 returncode 语义不变
"""

from __future__ import annotations

import logging
import subprocess
import time
from types import SimpleNamespace

import pytest

from vxbot.agent.tools import shell


def make_cfg(tmp_path, **overrides) -> SimpleNamespace:
    values = {
        "bash_timeout": 60,
        "output_limit": 8000,
        "workdir": str(tmp_path),
        "agent_shell": "auto",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_run_command_empty(tmp_path):
    assert shell.run_command("", make_cfg(tmp_path)) == "错误：命令为空。"


def test_run_command_success_and_nonzero_exit(tmp_path):
    """验收 2：常规命令成功/失败输出与 returncode 行为不变。"""
    assert "vxbot-shell-ok" in shell.run_command("echo vxbot-shell-ok", make_cfg(tmp_path))
    result = shell.run_command('bash -c "echo out; echo err >&2; exit 3"', make_cfg(tmp_path))
    assert "out" in result and "err" in result
    assert "[exit code 3]" in result


def test_run_command_start_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(shell, "build_command_line", lambda *a, **k: ["/nonexistent-shell-xyz-123"])
    result = shell.run_command("echo hi", make_cfg(tmp_path))
    assert "命令启动失败" in result


def test_timeout_returns_without_orphan_grandchildren(tmp_path):
    """验收 1：后台孙进程持有管道时，timeout=1 下 3 秒内返回且无残留孙进程。"""
    cmd = "echo started; sleep 53 & wait"
    start = time.monotonic()
    result = shell.run_command(cmd, make_cfg(tmp_path, bash_timeout=1))
    elapsed = time.monotonic() - start
    assert elapsed < 3.0, f"超时清理未在 3 秒内返回：{elapsed:.1f}s"
    assert "started" in result  # 超时前已有输出保留
    assert "命令超时（1s）" in result  # 明确标注 timed_out
    probe = subprocess.run(["pgrep", "-f", "sleep 53"], capture_output=True)
    assert probe.returncode != 0, f"残留孙进程：{probe.stdout}"


def test_timeout_sigkill_when_sigterm_ignored(tmp_path):
    """SIGTERM 被忽略（trap '' TERM 被孙进程继承）时，宽限后 SIGKILL 整组。"""
    cmd = "trap '' TERM; sleep 47 & wait"
    start = time.monotonic()
    result = shell.run_command(cmd, make_cfg(tmp_path, bash_timeout=0.5))
    elapsed = time.monotonic() - start
    assert elapsed < 4.0, f"SIGKILL 清理耗时异常：{elapsed:.1f}s"
    assert "命令超时（0.5s）" in result
    probe = subprocess.run(["pgrep", "-f", "sleep 47"], capture_output=True)
    assert probe.returncode != 0, f"残留孙进程：{probe.stdout}"


def test_kill_group_windows_uses_taskkill(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(shell.os, "name", "nt")
    monkeypatch.setattr(shell.subprocess, "run", lambda args, **k: calls.append(list(args)) or SimpleNamespace())
    proc = SimpleNamespace(pid=4242, communicate=lambda timeout=None: ("", ""))
    shell._kill_process_group(proc)
    assert calls == [["taskkill", "/T", "/F", "/PID", "4242"]]


def test_kill_group_tolerates_process_lookup(monkeypatch):
    """进程组已自行退出（ProcessLookupError）：不发信号也不抛异常。"""
    killed: list[int] = []
    monkeypatch.setattr(
        shell.os, "killpg", lambda pid, sig: killed.append((pid, sig)) or (_ for _ in ()).throw(ProcessLookupError())
    )
    proc = SimpleNamespace(pid=999, communicate=lambda timeout=None: ("", ""))
    shell._kill_process_group(proc)
    assert killed == [(999, 15)]  # 只发过一次 SIGTERM，组已退出直接返回


def test_kill_group_sigkill_lookup_error(monkeypatch):
    """SIGTERM 宽限超时后升级 SIGKILL；SIGKILL 时组恰已退出则吞掉 ProcessLookupError。"""
    sent: list[int] = []

    def fake_killpg(pid: int, s: int) -> None:
        sent.append(s)
        if s == 9:
            raise ProcessLookupError()

    monkeypatch.setattr(shell.os, "killpg", fake_killpg)
    calls = {"n": 0}

    def communicate(timeout: float | None = None):
        calls["n"] += 1
        if calls["n"] == 1:  # SIGTERM 宽限内未退出 → 升级 SIGKILL
            raise subprocess.TimeoutExpired("cmd", timeout or 0)
        return ("", "")

    proc = SimpleNamespace(pid=1, communicate=communicate)
    shell._kill_process_group(proc)
    assert sent == [15, 9]
    assert calls["n"] == 2  # SIGKILL 后第二次回收成功


class _HangingProc:
    """模拟 SIGKILL 后 communicate 仍超时的极端进程（覆盖兜底清理路径）。"""

    pid = 12345

    def __init__(self) -> None:
        self.killed = False

    def communicate(self, timeout: float | None = None):
        raise subprocess.TimeoutExpired("cmd", timeout or 0)

    def kill(self) -> None:
        self.killed = True


def test_kill_group_sigkill_fallback_and_final_guard(monkeypatch, caplog):
    monkeypatch.setattr(shell.os, "killpg", lambda pid, sig: None)
    proc = _HangingProc()
    with caplog.at_level(logging.ERROR):
        shell._kill_process_group(proc)
    assert proc.killed  # SIGKILL 整组无效时，最终对直接子进程 proc.kill()
    assert "仍无法回收输出" in caplog.text


@pytest.mark.parametrize("sig_name,sig", [("SIGTERM", 15), ("SIGKILL", 9)])
def test_kill_group_signals_order(monkeypatch, sig_name, sig):
    """SIGTERM 优雅退出则不发 SIGKILL；SIGTERM 超时才升级 SIGKILL。"""
    sent: list[int] = []
    monkeypatch.setattr(shell.os, "killpg", lambda pid, s: sent.append(s))
    if sig_name == "SIGTERM":
        proc = SimpleNamespace(pid=1, communicate=lambda timeout=None: ("", ""))
        shell._kill_process_group(proc)
    else:
        calls = {"n": 0}

        def flaky_communicate(timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:  # 第一次（SIGTERM 宽限）超时 → 升级 SIGKILL
                raise subprocess.TimeoutExpired("cmd", timeout or 0)
            return ("", "")

        proc = SimpleNamespace(pid=1, communicate=flaky_communicate)
        shell._kill_process_group(proc)
    assert sent == [15] + ([9] if sig_name == "SIGKILL" else [])
