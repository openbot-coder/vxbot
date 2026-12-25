"""issue #33：requests 依赖显式声明。

rsi/judge.py 与 rsi/reflect_job.py 直接 import requests，
但 pyproject.toml 依赖表未声明（仅靠环境传递依赖），
干净环境安装后 import 会失败。显式声明 + 锁文件同步。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_requests_declared_in_pyproject():
    """pyproject dependencies 必须显式声明 requests>=2.31。"""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    matches = [d for d in deps if d.startswith("requests>=")]
    assert matches, f"pyproject dependencies 未声明 requests，现有依赖：{deps}"
    assert "requests>=2.31.0" in matches[0] or matches[0] == "requests>=2.31.0"


def test_uv_lock_contains_requests():
    """uv.lock 与 pyproject 同步：requests 已锁版本。"""
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "requests"' in text, "uv.lock 中缺少 requests 条目"
