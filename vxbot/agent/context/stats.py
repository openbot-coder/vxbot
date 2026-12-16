"""压缩统计落盘（compaction_stats.json）。"""

from __future__ import annotations

import json
from pathlib import Path

STATS_NAME = "compaction_stats.json"


def read_stats(state_dir: Path) -> dict[str, int]:
    path = Path(state_dir) / STATS_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): int(v) for k, v in data.items() if isinstance(v, (int, float))}


def record_stat(state_dir: Path, key: str, n: int = 1) -> None:
    path = Path(state_dir) / STATS_NAME
    stats = read_stats(state_dir)
    stats[key] = int(stats.get(key, 0)) + n
    try:
        path.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass
