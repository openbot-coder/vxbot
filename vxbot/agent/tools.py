"""bash 工具：在工作目录执行 shell 命令并回收输出。"""

from __future__ import annotations

import subprocess
from pathlib import Path

from ..config import Config
from ..util import truncate


def run_bash(command: str, cfg: Config, full_path: Path | None = None) -> str:
    if not command:
        return "错误：命令为空。"  # pragma: no cover - 防御分支
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=cfg.workdir,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=cfg.bash_timeout,
        )
    except subprocess.TimeoutExpired:  # pragma: no cover - 命令超时/启动失败，系统 IO 边界
        return f"命令超时（{cfg.bash_timeout}s）：{command}"
    except OSError as exc:  # pragma: no cover
        return f"命令启动失败：{exc}"
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode:  # pragma: no cover - 非零退出码展示
        output += f"\n[exit code {result.returncode}]"
    return truncate(output, cfg.output_limit, full_path)
