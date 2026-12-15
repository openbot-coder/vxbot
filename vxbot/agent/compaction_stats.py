"""压缩统计：JSON 累加落盘，bot-cli compaction-stats 可查。

issue #13 圆桌决议：压缩失败不能静默，计数必须持久化（日志会被轮转）。
"""

from __future__ import annotations

import json
from pathlib import Path

STATS_NAME = "compaction_stats.json"


def read_stats(state_dir: Path) -> dict[str, int]:
    """读统计；文件不存在或损坏时返回空字典（不影响主流程）。"""
    path = Path(state_dir) / STATS_NAME
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {k: int(v) for k, v in data.items() if isinstance(v, int)}


def record_stat(state_dir: Path, event: str) -> None:
    """累加一次事件计数，原子写回。"""
    data = read_stats(state_dir)
    data[event] = data.get(event, 0) + 1
    root = Path(state_dir)
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / (STATS_NAME + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(root / STATS_NAME)
