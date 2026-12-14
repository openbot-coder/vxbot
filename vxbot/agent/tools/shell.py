"""命令执行工具：按平台/配置选择 bash / cmd / powershell 执行命令并回收输出。"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from ...config import Config
from ...util import redact_secrets, truncate

SHELL_BASH = "bash"
SHELL_CMD = "cmd"
SHELL_POWERSHELL = "powershell"
SHELLS = (SHELL_BASH, SHELL_CMD, SHELL_POWERSHELL)

# Windows 控制台默认 GBK：先把活动页/输出编码切到 UTF-8，再执行用户命令
CMD_UTF8_PREFIX = "chcp 65001 >nul & "
PS_UTF8_PREFIX = "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "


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


def run_command(command: str, cfg: Config, full_path: Path | None = None) -> str:
    if not command:
        return "错误：命令为空。"  # pragma: no cover - 防御分支
    try:
        result = subprocess.run(
            build_command_line(command, resolve_shell(cfg)),
            cwd=cfg.workdir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            # 子进程不得占用终端 stdin：否则会吃掉回车，表现为「卡住要按回车才继续」
            stdin=subprocess.DEVNULL,
            timeout=cfg.bash_timeout,
        )
    except subprocess.TimeoutExpired:  # pragma: no cover - 命令超时/启动失败，系统 IO 边界
        return f"命令超时（{cfg.bash_timeout}s）：{command}"
    except OSError as exc:  # pragma: no cover
        return f"命令启动失败：{exc}"
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode:  # pragma: no cover - 非零退出码展示
        output += f"\n[exit code {result.returncode}]"
    # 脱敏后再截断：tool result 回模型与落盘文件都不保留明文密钥
    return truncate(redact_secrets(output), cfg.output_limit, full_path)
