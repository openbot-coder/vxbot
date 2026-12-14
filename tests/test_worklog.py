"""#6 WorkLog 验收：写入、检索、分页回读、scope 隔离与脱敏。"""

from __future__ import annotations

from vxbot.agent.memory import worklog


def test_append_and_read_worklog(tmp_path):
    meta = worklog.append_result(tmp_path, "bot:chat1", "bash", "line one\nline two\nsk-abcdefgh12345678")
    assert "error" not in meta and meta["scope"] == "bot:chat1"
    text = worklog.read_work_log(tmp_path, "bot:chat1", meta["id"])
    assert text and "line one" in text
    assert "sk-abcdefgh12345678" not in text and "***" in text


def test_search_worklog(tmp_path):
    worklog.append_result(tmp_path, "bot:chat1", "bash", "alpha result found here")
    worklog.append_result(tmp_path, "bot:chat1", "grep", "beta result")
    hits = worklog.search_work_log(tmp_path, "bot:chat1", "ALPHA", top_k=5)
    assert hits and "alpha" in hits[0]["snippet"].lower()
    assert worklog.search_work_log(tmp_path, "bot:chat1", "   ") == []


def test_scope_isolation(tmp_path):
    meta = worklog.append_result(tmp_path, "bot:chat1", "bash", "secret alpha")
    assert worklog.search_work_log(tmp_path, "bot:chat2", "alpha") == []
    assert worklog.read_work_log(tmp_path, "bot:chat2", meta["id"]) is None


def test_pagination(tmp_path):
    content = "\n".join(f"line {i}" for i in range(100))
    meta = worklog.append_result(tmp_path, "bot:chat1", "bash", content)
    page = worklog.read_work_log(tmp_path, "bot:chat1", meta["id"], offset=10, limit=5)
    assert "line 10" in page and "line 15" not in page


def test_worklog_dir_and_missing(tmp_path):
    assert worklog.worklog_dir(tmp_path) == tmp_path / "worklog"
    assert worklog.search_work_log(tmp_path, "none", "x") == []
    assert worklog.read_work_log(tmp_path, "none", "x") is None


def test_large_content_clamped(tmp_path):
    meta = worklog.append_result(tmp_path, "bot:chat1", "bash", "x" * (worklog.MAX_RECORD_CHARS + 100))
    text = worklog.read_work_log(tmp_path, "bot:chat1", meta["id"])
    assert len(text) <= worklog.MAX_RECORD_CHARS + 200
