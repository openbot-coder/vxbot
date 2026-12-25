"""issue #31：EventEnvelope.ts 统一 epoch 语义 + events-fix-ts 迁移命令。

历史实现 ts 默认取 loop.time()（进程内单调时钟）或 0.0（无事件循环时），
落库 events.db 后既非 Unix 时间戳也无法按真实时间查询。修复后：
- 默认 time.time()（墙钟 epoch 秒），有无事件循环语义一致；
- 显式传入的 ts 保留（回放/测试场景）；
- bot-cli events-fix-ts 备份后清理历史异常行（ts < 1e9）。
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from vxbot import bot_cli
from vxbot.bot_cli import cmd_events_fix_ts
from vxbot.bus.core import EventEnvelope


def _args(tmp_path: Path, apply: bool = False) -> argparse.Namespace:
    return argparse.Namespace(workspace=str(tmp_path), state_dir=str(tmp_path / "st"), apply=apply, log_level="ERROR")


# ---------- EventEnvelope.ts 默认值 ----------


def test_envelope_ts_defaults_to_epoch_without_loop() -> None:
    """无事件循环时 ts 也是 epoch 秒（旧实现在该场景为 0.0）。"""
    e = EventEnvelope(topic="t", payload="x")
    assert abs(e.ts - time.time()) < 1
    assert e.ts > 1e9  # 0.0 不再出现


def test_envelope_ts_defaults_to_epoch_inside_running_loop() -> None:
    """有事件循环时 ts 仍是 epoch 秒（旧实现在该场景为 loop.time() 单调时钟）。"""

    async def _mk() -> float:
        return EventEnvelope(topic="t", payload="x").ts

    ts = asyncio.run(_mk())
    assert abs(ts - time.time()) < 1
    assert ts > 1e9


def test_envelope_explicit_ts_is_preserved() -> None:
    """显式传入 ts（回放/测试）保持原值。"""
    assert EventEnvelope(topic="t", payload="x", ts=12345.5).ts == 12345.5


# ---------- events-fix-ts 迁移命令 ----------


def _mk_db(db: Path, rows: list[tuple[str, float, str]]) -> None:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("CREATE TABLE events (event_id TEXT PRIMARY KEY, ts REAL, topic TEXT)")
        conn.executemany("INSERT INTO events VALUES (?, ?, ?)", rows)
        conn.commit()
    finally:
        conn.close()


def test_events_fix_ts_missing_db(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """库文件不存在时直接返回、不报错。"""
    assert cmd_events_fix_ts(_args(tmp_path)) == 0
    assert "不存在" in capsys.readouterr().out


def test_events_fix_ts_no_bad_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """全部 ts 正常（>= 1e9）时无需处理。"""
    db = tmp_path / "st" / "events.db"
    _mk_db(db, [("ok1", time.time(), "im.message"), ("ok2", time.time() - 60, "agent.result")])
    assert cmd_events_fix_ts(_args(tmp_path)) == 0
    assert "无异常行" in capsys.readouterr().out
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
    finally:
        conn.close()


def test_events_fix_ts_dry_run_reports_without_change(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """默认 dry-run：报告异常行示例，不修改任何数据。"""
    db = tmp_path / "st" / "events.db"
    _mk_db(
        db,
        [
            ("bad1", 0.0, "im.message"),  # 旧实现无 loop 场景
            ("bad2", 3600.5, "agent.result"),  # 旧实现 loop.time() 场景
            ("good", time.time(), "im.message"),
        ],
    )
    assert cmd_events_fix_ts(_args(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "2 行异常" in out and "bad1" in out
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3  # 未删
        assert list(conn.execute("SELECT COUNT(*) FROM events WHERE ts < 1e9"))[0][0] == 2
    finally:
        conn.close()


def test_events_fix_ts_apply_backs_up_and_deletes(tmp_path: Path) -> None:
    """--apply：先备份库文件，删除异常行、保留正常行。"""
    db = tmp_path / "st" / "events.db"
    good_ts = time.time()
    _mk_db(db, [("bad1", 0.0, "im.message"), ("bad2", 3600.5, "agent.result"), ("good", good_ts, "im.message")])
    assert cmd_events_fix_ts(_args(tmp_path, apply=True)) == 0
    backups = list(db.parent.glob("events.db.bak-*"))
    assert len(backups) == 1  # 已备份
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1  # 只剩正常行
        assert conn.execute("SELECT event_id, ts FROM events").fetchone() == ("good", good_ts)
    finally:
        conn.close()
    # 备份文件仍含 3 行原始数据
    bconn = sqlite3.connect(backups[0])
    try:
        assert bconn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
    finally:
        bconn.close()


def test_events_fix_ts_cli_dispatch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """bot-cli events-fix-ts 子命令分发可达（main → cmd_events_fix_ts）。"""
    db = tmp_path / "st" / "events.db"
    _mk_db(db, [("bad", 0.0, "im.message"), ("good", time.time(), "im.message")])
    with pytest.raises(SystemExit) as ei:
        bot_cli.main(
            ["events-fix-ts", "--state-dir", str(tmp_path / "st"), "--log-level", "ERROR"]
        )
    assert ei.value.code == 0
    assert "dry-run" in capsys.readouterr().out
