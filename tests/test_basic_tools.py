"""基础文件工具验收：ls/read_file/glob/grep/write_file/str_replace。"""

from __future__ import annotations

from pathlib import Path

import pytest

from vxbot.agent import basic_tools as bt


@pytest.fixture()
def work(tmp_path: Path) -> Path:
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    (tmp_path / "sub" / "b.txt").write_text("ALPHA one\nother\n", encoding="utf-8")
    (tmp_path / "sub" / "c.md").write_text("# title\nnope\n", encoding="utf-8")
    return tmp_path


def test_resolve_path(work: Path):
    assert bt.resolve_path(work, "a.txt") == work / "a.txt"
    assert bt.resolve_path(work, str(work / "a.txt")) == work / "a.txt"


def test_list_dir(work: Path):
    out = bt.list_dir(".", work, 8000)
    assert out.startswith("d  sub") and "f  a.txt" in out
    assert "路径不存在" in bt.list_dir("missing", work, 8000)
    assert "不是目录" in bt.list_dir("a.txt", work, 8000)


def test_list_dir_empty(tmp_path: Path):
    assert "空目录" in bt.list_dir(".", tmp_path, 8000)


def test_read_file(work: Path):
    out = bt.read_file("a.txt", work)
    assert "共 3 行" in out and "1: alpha" in out and "3: gamma" in out
    out2 = bt.read_file("a.txt", work, offset=2, limit=1)
    assert "2: beta" in out2 and "1: alpha" not in out2
    assert "文件不存在" in bt.read_file("missing", work)
    assert "不是文件" in bt.read_file("sub", work)


def test_glob_files(work: Path):
    out = bt.glob_files("**/*.txt", ".", work, 8000)
    assert "a.txt" in out and "b.txt" in out and "c.md" not in out
    assert "无匹配" in bt.glob_files("*.zzz", ".", work, 8000)
    assert "目录不存在" in bt.glob_files("*", "missing", work, 8000)


def test_grep_files(work: Path):
    out = bt.grep_files("alpha", ".", work, 8000)
    assert "a.txt:1: alpha" in out and "b.txt:1: ALPHA" not in out  # 默认大小写敏感
    assert "ALPHA" in bt.grep_files("(?i)alpha", ".", work, 8000)
    assert "a.txt:1" in bt.grep_files("alpha", "a.txt", work, 8000)
    assert "c.md" not in bt.grep_files("alpha", ".", work, 8000, glob_pattern="*.txt")
    assert "无匹配" in bt.grep_files("zzz", ".", work, 8000)
    assert "路径不存在" in bt.grep_files("x", "missing", work, 8000)
    assert "正则无效" in bt.grep_files("[", ".", work, 8000)
    assert bt.grep_files("alpha", ".", work, 8000, max_results=1).count("alpha") <= 2


def test_write_and_str_replace(work: Path):
    out = bt.write_file("new/deep/x.txt", "one two one", work)
    assert "已写入" in out and (work / "new/deep/x.txt").exists()
    target = work / "new/deep/x.txt"

    out = bt.str_replace("new/deep/x.txt", "two", "TWO", work)
    assert "已替换 1 处" in out and target.read_text(encoding="utf-8") == "one TWO one"

    out = bt.str_replace("new/deep/x.txt", "one", "1", work)
    assert "找到 2 处匹配" in out and target.read_text(encoding="utf-8") == "one TWO one"

    out = bt.str_replace("new/deep/x.txt", "one", "1", work, replace_all=True)
    assert "已替换 2 处" in out and target.read_text(encoding="utf-8") == "1 TWO 1"

    assert "未找到" in bt.str_replace("new/deep/x.txt", "zzz", "x", work)
    assert "不能为空" in bt.str_replace("new/deep/x.txt", "", "x", work)
    assert "文件不存在" in bt.str_replace("missing", "a", "b", work)


def test_truncate_short_circuit(work: Path):
    assert bt.list_dir(".", work, 1).count("…") >= 1
