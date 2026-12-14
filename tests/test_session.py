"""记忆库路径与索引注入验收（memory.md 机制已在 v0.6.1 废弃）。"""

from __future__ import annotations

from vxbot.agent.memory import wiki as wiki_mod


def test_memory_root_migrates_legacy_wiki(tmp_path):
    legacy = tmp_path / "wiki"
    legacy.mkdir()
    (legacy / "SCHEMA.md").write_text("# Wiki 写入规范\n把事实写进 wiki。", encoding="utf-8")
    (legacy / "index.md").write_text("# Wiki 索引", encoding="utf-8")
    (legacy / "log.md").write_text("# 操作日志\n* Init: 初始化 wiki 于旧路径", encoding="utf-8")

    root = wiki_mod.memory_root(tmp_path)

    assert root == tmp_path / "memory" and root.is_dir()
    assert not legacy.exists()  # 旧目录已整体迁移
    assert "# Memory 写入规范" in (root / "SCHEMA.md").read_text(encoding="utf-8")
    assert "写进 memory" in (root / "SCHEMA.md").read_text(encoding="utf-8")
    assert "# Memory 索引" in (root / "index.md").read_text(encoding="utf-8")
    assert "初始化 memory" in (root / "log.md").read_text(encoding="utf-8")


def test_memory_root_no_legacy(tmp_path):
    assert wiki_mod.memory_root(tmp_path) == tmp_path / "memory"
    assert wiki_mod.wiki_root(tmp_path) == tmp_path / "memory"  # 兼容别名


def test_read_index_for_context_limits_and_notice(tmp_path):
    root = wiki_mod.memory_root(tmp_path)
    wiki_mod.init_bundle(root)
    index = root / "index.md"
    index.write_text("\n".join(f"line {i}" for i in range(520)), encoding="utf-8")

    text, total = wiki_mod.read_index_for_context(root)

    assert total == 520
    assert "line 499" in text and "line 519" not in text
    assert "还有正文" in text and "read_file" in text
    assert wiki_mod.index_line_count(root) == 520


def test_read_index_for_context_missing(tmp_path):
    assert wiki_mod.read_index_for_context(tmp_path / "not-exist") == ("", 0)
    assert wiki_mod.index_line_count(tmp_path / "not-exist") == 0


def test_memory_root_merges_legacy_wiki_into_existing_memory(tmp_path):
    """旧 memory.md 目录已存在时，wiki/ 内容应并入而非被跳过。"""
    target = tmp_path / "memory"
    target.mkdir()
    (target / "oldtask.md").write_text("旧任务级记忆", encoding="utf-8")
    legacy = tmp_path / "wiki"
    legacy.mkdir()
    (legacy / "index.md").write_text("# Wiki 索引", encoding="utf-8")
    (legacy / "facts").mkdir()
    (legacy / "facts" / "a.md").write_text("事实正文", encoding="utf-8")

    root = wiki_mod.memory_root(tmp_path)

    assert root == target and not legacy.exists()
    assert (target / "oldtask.md").exists()  # 旧文件不丢
    assert (target / "facts" / "a.md").exists()
    assert "# Memory 索引" in (target / "index.md").read_text(encoding="utf-8")
    # 幂等：再次调用不重复迁移
    assert wiki_mod.memory_root(tmp_path) == target
