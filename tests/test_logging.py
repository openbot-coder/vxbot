"""日志基建：级别规范化、落盘、SDK 降噪。"""

from __future__ import annotations

import logging

import pytest

from vxbot.util import (
    _SDK_INFO_NOISE,
    normalize_log_level,
    sdk_logger,
    setup_logging,
)


def test_normalize_log_level():
    assert normalize_log_level(None) == "INFO"
    assert normalize_log_level("debug") == "DEBUG"
    assert normalize_log_level("WARN") == "WARNING"
    assert normalize_log_level("error") == "ERROR"
    with pytest.raises(SystemExit, match="log_level"):
        normalize_log_level("TRACE")


def test_setup_logging_writes_file_and_filters_level(tmp_path):
    log_dir = tmp_path / "logs"
    setup_logging("INFO", log_dir=log_dir)
    logger = logging.getLogger("vxbot.test")
    logger.info("应该进文件")
    logger.debug("不该出现")
    for h in logging.getLogger("vxbot").handlers:
        h.flush()
    text = (log_dir / "vxbot.log").read_text(encoding="utf-8")
    assert "应该进文件" in text
    assert "不该出现" not in text

    setup_logging("DEBUG", log_dir=log_dir)
    logger.debug("DEBUG 现在可见")
    for h in logging.getLogger("vxbot").handlers:
        h.flush()
    text = (log_dir / "vxbot.log").read_text(encoding="utf-8")
    assert "DEBUG 现在可见" in text


def test_setup_logging_without_dir_skips_file():
    setup_logging("INFO", log_dir=None)
    assert logging.getLogger("vxbot").level == logging.INFO


def test_setup_logging_handles_unwritable_dir(tmp_path):
    # 文件当目录用 → OSError 路径
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("x", encoding="utf-8")
    setup_logging("INFO", log_dir=blocked / "logs")
    assert logging.getLogger("vxbot").handlers  # stderr 仍在


def test_sdk_logger_levels_and_noise():
    records: list[tuple[int, str]] = []

    class Rec(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append((record.levelno, record.getMessage()))

    root = logging.getLogger("vxbot")
    root.setLevel(logging.DEBUG)
    rec = Rec()
    root.addHandler(rec)
    try:
        sdk = sdk_logger()
        sdk.debug("heartbeat")
        sdk.info("Reply message sent via WebSocket, reqId=1")
        sdk.info("Authenticated")
        sdk.warn("Client already connected")
        sdk.error("boom")
    finally:
        root.removeHandler(rec)

    assert ("heartbeat" in [m for _, m in records]) and any(
        level == logging.DEBUG for level, m in records if m == "heartbeat"
    )
    assert any(level == logging.DEBUG and "Reply message sent" in m for level, m in records)
    assert any(level == logging.INFO and m == "Authenticated" for level, m in records)
    assert any(level == logging.WARNING and m == "Client already connected" for level, m in records)
    assert any(level == logging.ERROR and m == "boom" for level, m in records)


def test_sdk_info_noise_regex():
    assert _SDK_INFO_NOISE.search("Reply ack received")
    assert not _SDK_INFO_NOISE.search("WeCom 任务完成")
