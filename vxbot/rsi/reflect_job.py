#!/usr/bin/env python3
"""反思事件采集与归因（RSI P1 接线，对应 docs/rsi-implementation-plan.md §P1）。

事件源三类（对应「反思事件自动采集：cron 失败/超时/用户打回」）：
1. --events <file.jsonl>   结构化事件文件：采集器写入后落此
2. --scan-log <file>       日志粗采集：截取 Traceback / ERROR 段生成事件（可多次）
3. stdin                   与 --events 同格式（管道喂入）

处理链：load → ReflexionEvent → reflexion.process_event(generate=轻量 LLM, lessons_path)
      → 质检通过的结构化教训（cause/lesson/trigger/evidence）追加到 lessons 文件。

约束（与 docs/rsi-implementation-plan.md §P2 声明一致）：
- lessons 落独立文件 rsi-lessons.jsonl（reflexion 自有 schema），不并入
  workspace/memory/lessons.jsonl（两者 schema 不同，融合是 P2 lessons→index 管线的事）；
- 不写 memory index、不自动改历史条目（只 append）；
- 归因失败（无 VXQUANT_API_KEY / LLM 质检不过）→ 事件丢弃并计数，绝不写「无教训」废话。

用法：
  python -m vxbot.rsi.reflect_job --events failures.jsonl
  python -m vxbot.rsi.reflect_job --scan-log /home/qbot/logs/task-scheduler.err.log
  cat events.jsonl | python -m vxbot.rsi.reflect_job --stdin
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .reflexion import ReflexionEvent, default_lessons_path, process_event

LLM_API = "https://api.vxquant.com/v1/chat/completions"
LLM_MODEL = "fast"


def make_generate():
    """轻量归因 LLM（vxquant fast，同步、单次调用）。返回 (fn | None, 不可用原因)。"""
    api_key = os.environ.get("VXQUANT_API_KEY", "")
    if not api_key:
        return None, "VXQUANT_API_KEY 未设置"

    import requests

    def generate(prompt: str) -> str:
        payload = {
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
            "max_tokens": 800,
        }
        resp = requests.post(
            LLM_API,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"].get("content") or ""

    return generate, ""


def load_events_jsonl(path: Path) -> list[ReflexionEvent]:
    events: list[ReflexionEvent] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            events.append(
                ReflexionEvent(
                    kind=str(data.get("kind", "unknown")),
                    task=str(data.get("task", "")),
                    summary=str(data.get("summary", "")),
                    evidence=str(data.get("evidence", "")),
                    domain=str(data.get("domain", "")),
                )
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            print(f"[skip] {path}:{lineno}: {exc}", file=sys.stderr)
    return events


def scan_log(path: Path, limit: int = 6) -> list[ReflexionEvent]:
    """日志粗采集：每个 Traceback 块生成一个事件；无 Traceback 时收集含 ERROR 的行。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    blocks: list[str] = []
    current: list[str] = []
    error_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("Traceback (most recent call last)"):
            if current:
                blocks.append("\n".join(current))
            current = [line]
        elif current:
            if line[:1].isspace() or line.startswith(("File ", "raise ", "The above")):
                current.append(line)
            else:
                blocks.append("\n".join(current))
                current = []
        elif "ERROR" in line:
            error_lines.append(line)
    if current:
        blocks.append("\n".join(current))
    if not blocks and error_lines:
        blocks = ["\n".join(error_lines)]

    events: list[ReflexionEvent] = []
    for block in blocks[:limit]:
        lines = block.splitlines()
        events.append(
            ReflexionEvent(
                kind="log-error",
                task=f"log:{path.name}",
                summary=lines[0][:200],
                evidence="\n".join(lines[-4:])[:800],
                domain="",
            )
        )
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RSI 反思事件采集与归因（P1）")
    parser.add_argument("--events", type=Path, help="结构化事件 JSONL 文件")
    parser.add_argument("--scan-log", type=Path, action="append", default=[], help="日志文件（可多次）")
    parser.add_argument("--stdin", action="store_true", help="从 stdin 读事件 JSONL")
    parser.add_argument(
        "--lessons",
        type=Path,
        default=None,
        help="lessons.jsonl 落盘路径（默认 RSI_LESSONS_PATH 或 ~/.vxbot/memory/rsi-lessons.jsonl）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只列出事件，不调 LLM 不写文件")
    args = parser.parse_args(argv)
    args.lessons = args.lessons or default_lessons_path()

    events: list[ReflexionEvent] = []
    if args.events:
        events += load_events_jsonl(args.events)
    for log in args.scan_log:
        events += scan_log(log)
    if args.stdin:
        events += load_events_jsonl(Path("/dev/stdin"))

    if not events:
        print("no events")
        return 0

    if args.dry_run:
        for ev in events:
            print(f"[dry-run] {ev.kind} {ev.task}: {ev.summary[:80]}")
        print(f"events={len(events)} (dry-run, not processed)")
        return 0

    generate, reason = make_generate()
    if generate is None:
        print(f"generate unavailable: {reason}; events={len(events)} unprocessed", file=sys.stderr)
        return 2

    ok = sum(process_event(ev, generate, args.lessons) for ev in events)
    print(f"events={len(events)} lessons_appended={ok} dropped={len(events) - ok}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())  # pragma: no cover - 进程退出入口
