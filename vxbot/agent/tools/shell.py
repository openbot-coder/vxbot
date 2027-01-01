"""命令执行工具：按平台/配置选择 bash / cmd / powershell 执行命令并回收输出。

超时安全（issue #26）：子进程以独立进程组启动（POSIX start_new_session）；超时后
先 SIGTERM 整组、短暂宽限后 SIGKILL（Windows 用 taskkill /T /F），再带兜底超时回收
输出——否则后台孙进程继承 stdout/stderr 管道，communicate() 会等管道 EOF 永久阻塞，
工具线程永不返回。
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from pathlib import Path
from typing import Any

from ...config import Config
from ...util import redact_secrets, truncate

logger = logging.getLogger(__name__)

SHELL_BASH = "bash"
SHELL_CMD = "cmd"
SHELL_POWERSHELL = "powershell"
SHELLS = (SHELL_BASH, SHELL_CMD, SHELL_POWERSHELL)

# Windows 控制台默认 GBK：先把活动页/输出编码切到 UTF-8，再执行用户命令
CMD_UTF8_PREFIX = "chcp 65001 >nul & "
PS_UTF8_PREFIX = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "

# 超时清理时 SIGTERM 优雅退出的宽限秒数；SIGKILL 后管道必然 EOF，仍以该值兜底
KILL_GRACE_SECONDS = 1.0


def resolve_shell(cfg: Config, platform: str | None = None) -> str:
    """显式配置（agent.shell / AGENT_SHELL）优先；auto 时 Windows 用 powershell，类 Unix 用 bash。"""
    name = str(getattr(cfg, "agent_shell", "") or "auto").strip().lower()
    if name in SHELLS:
        return name
    return SHELL_POWERSHELL if (platform or os.name) == "nt" else SHELL_BASH


def build_command_line(command: str, shell: str, platform: str | None = None) -> str | list[str]:
    """构造执行形态：cmd/powershell 用原始命令行字符串（避免二次加引号），bash 用 argv 列表。"""
    if shell == SHELL_CMD:
        return f"cmd /d /c {CMD_UTF8_PREFIX + command}"
    if shell == SHELL_POWERSHELL:
        exe = "powershell" if (platform or os.name) == "nt" else "pwsh"
        return f"{exe} -NoProfile -NonInteractive -Command {PS_UTF8_PREFIX + command}"
    return ["bash", "-c", command]


def _popen_shell(line: str | list[str], cwd: str) -> "subprocess.Popen[str]":
    """启动 shell 子进程：POSIX 下放入独立进程组，超时可整组清理（issue #26）。"""
    kwargs: dict[str, Any] = dict(
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        # 子进程不得占用终端 stdin：否则会吃掉回车，表现为「卡住要按回车才继续」
        stdin=subprocess.DEVNULL,
    )
    if os.name != "nt":  # start_new_session 仅 POSIX 支持
        kwargs["start_new_session"] = True
    return subprocess.Popen(line, **kwargs)


def _kill_process_group(proc: "subprocess.Popen[str]") -> None:
    """超时兜底：整组终止并回收输出，确保工具调用一定能返回（issue #26）。

    孙进程（如 `sleep 600 &`）继承 stdout/stderr 管道：只杀直接子进程 bash 不关闭
    管道写端，第二次 communicate() 会永久阻塞。故按进程组 SIGTERM → 宽限 → SIGKILL；
    Windows 无进程组，用 taskkill /T /F 连同子进程一并终止。
    """
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass  # 进程组已自行退出或无权限：无需再发信号
    try:
        proc.communicate(timeout=KILL_GRACE_SECONDS)  # 等待优雅退出与管道 EOF
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # 组已退出
    try:
        proc.communicate(timeout=KILL_GRACE_SECONDS)  # SIGKILL 后管道 EOF，正常立即返回
    except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL 后组内已无进程持有管道
        proc.kill()
        try:
            proc.communicate(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            logger.error("进程组清理后仍无法回收输出（pid=%s）", proc.pid)


def run_command(command: str, cfg: Config, full_path: Path | None = None) -> str:
    if not command:
        return "错误：命令为空。"
    try:
        proc = _popen_shell(build_command_line(command, resolve_shell(cfg)), cfg.workdir)
    except OSError as exc:
        return f"命令启动失败：{exc}"
    timed_out = False
    stdout = stderr = ""
    try:
        stdout, stderr = proc.communicate(timeout=cfg.bash_timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        try:
            stdout, stderr = proc.communicate(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:  # pragma: no cover - 兜底之上仍卡，输出按空处理
            stdout, stderr = "", ""
    output = (stdout or "") + (stderr or "")
    if timed_out:
        output += f"\n命令超时（{cfg.bash_timeout}s）：{command}"
    elif proc.returncode:
        output += f"\n[exit code {proc.returncode}]"
    # 脱敏后再截断：tool result 回模型与落盘文件都不保留明文密钥
    return truncate(redact_secrets(output), cfg.output_limit, full_path)
