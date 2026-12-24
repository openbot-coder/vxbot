"""工具层写盘容错验收：OSError（如 PermissionError）返回可读错误而非异常穿透终止 LLM 调用（回归 issue #18/#19）。

注意：测试不依赖 chmod 权限位——runner 作业容器以 root 运行，root 不受权限位约束；
改用「路径组件是普通文件（ENOTDIR）」「os.replace 目标是目录（EISDIR）」和 monkeypatch 构造确定性失败。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from vxbot.agent.tools import basic as bt


def _raise_permission_error(*_args, **_kwargs):
    raise PermissionError(13, "Permission denied")


def test_write_file_oserror_returns_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """_atomic_write 抛 OSError 时 write_file 返回错误信息并引导改用 shell + sudo，而非异常穿透。"""
    monkeypatch.setattr(bt, "_atomic_write", _raise_permission_error)
    out = bt.write_file("x.txt", "hello", workdir=tmp_path)
    assert "写入失败" in out
    assert "Permission denied" in out
    assert "sudo" in out


def test_write_file_enotdir_returns_message(tmp_path: Path):
    """真实文件系统下的 OSError（父路径是普通文件 → ENOTDIR）同样返回错误信息，root/非 root 均成立。"""
    (tmp_path / "blocker").write_text("I am a file", encoding="utf-8")
    out = bt.write_file("blocker/inner/x.txt", "hello", workdir=tmp_path)
    assert "写入失败" in out
    assert "Not a directory" in out


def test_str_replace_read_oserror_returns_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """str_replace 读取目标文件遇 OSError 返回错误信息而非异常穿透。"""
    target = tmp_path / "a.txt"
    target.write_text("alpha", encoding="utf-8")

    def broken_read(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_text", broken_read)
    out = bt.str_replace(str(target), "alpha", "beta", workdir=tmp_path)
    assert "读取失败" in out
    assert "Permission denied" in out


def test_str_replace_write_oserror_returns_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """str_replace 写回目标文件遇 OSError 返回错误信息并引导改用 shell + sudo。"""
    target = tmp_path / "a.txt"
    target.write_text("alpha", encoding="utf-8")
    monkeypatch.setattr(bt, "_atomic_write", _raise_permission_error)
    out = bt.str_replace(str(target), "alpha", "beta", workdir=tmp_path)
    assert "写入失败" in out
    assert "Permission denied" in out
    assert "sudo" in out


def test_atomic_write_cleanup_failure_does_not_mask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """临时文件清理失败被静默容忍：os.replace 的真实异常（EISDIR）不被 unlink 的异常掩盖。"""
    target_dir = tmp_path / "d"
    target_dir.mkdir()

    def broken_unlink(self, *args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "unlink", broken_unlink)
    with pytest.raises(IsADirectoryError, match="Is a directory"):
        bt._atomic_write(target_dir, "hello")
