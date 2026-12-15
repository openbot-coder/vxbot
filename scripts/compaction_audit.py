#!/usr/bin/env python3
"""压缩治理每日自检（issue #13 P2-7）。

扫 state_dir/sessions.db 的 entries 与 compaction_stats.json，体检压缩健康度：
- 压缩次数 / 任务数 比
- 模板摘要占比（兜底模板 vs 模型摘要）
- 压缩计数器（compacted / selfcheck_skip / forced_prune / summary_* / template_fallback）

正常时无输出（schedule_job 不发消息）；发现异常时打印 WARN 明细（企微推送）。
用法：python3 scripts/compaction_audit.py [--state-dir /home/qbot/.vxbot] [--days 1]
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

TASK_PREFIX = "以下是企业微信"
COMP_PREFIX = "[上下文已裁剪"
TEMPLATE_MARK = "以下为固定栏目提示"


def collect(state_dir: Path, days: float) -> dict | None:
    db = state_dir / "sessions.db"
    if not db.exists():
        return None
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT entry_text FROM entries WHERE created_at >= ? AND entry_text IS NOT NULL",
            (cutoff,),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()

    tasks = 0
    comps = 0
    template = 0
    for (text,) in rows:
        t = text or ""
        if t.startswith(TASK_PREFIX):
            tasks += 1
        elif t.startswith(COMP_PREFIX):
            comps += 1
            if TEMPLATE_MARK in t:
                template += 1

    counters: dict[str, int] = {}
    stats_file = state_dir / "compaction_stats.json"
    try:
        counters = json.loads(stats_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pass
    return {
        "tasks": tasks,
        "compactions": comps,
        "template": template,
        "counters": counters,
        "days": days,
    }


def render(stats: dict) -> list[str]:
    """返回异常列表；空列表 = 健康（不输出、不推送）。"""
    warns: list[str] = []
    tasks = stats["tasks"]
    comps = stats["compactions"]
    template = stats["template"]
    counters = stats["counters"]

    if comps and tasks and comps / max(tasks, 1) > 0.5:
        warns.append(f"压缩频次偏高：{comps} 次压缩 / {tasks} 个任务（(>0.5)）")
    if comps >= 3 and template / max(comps, 1) >= 0.8:
        warns.append(f"模板摘要占比过高：{template}/{comps}（>=80%，主模型摘要疑似持续失败）")
    if counters.get("forced_prune", 0) > 0:
        warns.append(f"出现强制确定性裁剪 {counters['forced_prune']} 次（压缩连续自检失败）")
    if counters.get("selfcheck_skip", 0) > 0 and counters.get("compacted", 0) == 0:
        warns.append(f"自检跳过 {counters['selfcheck_skip']} 次且无成功压缩（压缩失效）")

    if warns:
        return (
            [f"压缩自检告警（近 {stats['days']} 天）："]
            + [f"- {w}" for w in warns]
            + [f"- counters: {json.dumps(counters, ensure_ascii=False)}"]
        )
    return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state-dir", default="/home/qbot/.vxbot")
    ap.add_argument("--days", type=float, default=1.0)
    args = ap.parse_args()
    stats = collect(Path(args.state_dir), args.days)
    if stats is None:
        print("压缩自检：sessions.db 不可读或不存在")
        return 1
    lines = render(stats)
    if lines:
        print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
