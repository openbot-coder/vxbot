"""issue #34：worklog 记录 id 撞车修复（并行工具调用同毫秒写入）。

修复前 id = int(time.time()*1000)，同毫秒并行写两条记录 id 重复，
read_work_log 按 id 精确匹配取首条会回读到错误记录。
修复后 id = 毫秒时间戳 + uuid4 短后缀，id 全唯一、逐条精确读回。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from vxbot.agent.memory import worklog


def test_parallel_writes_ids_unique(tmp_path: Path):
    """并行工具调用连续写入 100 条记录，id 全唯一。"""
    ids = [worklog.append_result(tmp_path, "s", "bash", f"内容{i}")["id"] for i in range(100)]
    dup = [i for i in set(ids) if ids.count(i) > 1]
    assert not dup, f"出现重复 id：{dup[:3]}"


def test_read_work_log_exact_match_roundtrip(tmp_path: Path):
    """100 条记录逐条按 id 精确读回，内容不错位。"""
    n = 100
    for i in range(n):
        worklog.append_result(tmp_path, "s", f"tool{i}", f"payload-{i}")
    path = worklog._path(tmp_path, "s")
    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(records) == n
    for r in records:
        hit = worklog.read_work_log(tmp_path, "s", r["id"])
        assert hit is not None and r["content"] in hit  # payload 逐条不同，命中即说明未错位


def test_id_format_keeps_ms_prefix(tmp_path: Path):
    """id 保持 str 类型且带毫秒时间戳前缀，兼容既有读接口语义。"""
    before = time.time() * 1000
    meta = worklog.append_result(tmp_path, "s", "bash", "x")
    after = time.time() * 1000
    assert isinstance(meta["id"], str)
    prefix = int(meta["id"].split("-")[0])
    assert int(before) - 1 <= prefix <= int(after) + 1
    assert len(meta["id"].split("-")[1]) == 8  # uuid4 短后缀
