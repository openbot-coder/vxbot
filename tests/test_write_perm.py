def test_write_file_permission_denied_returns_message(tmp_path):
    """write_file 对无权限系统路径应返回错误信息而非抛异常（回归：/etc/cron.d 写入打断 LLM 调用）。"""
    import os, sys
    sys.path.insert(0, "/tmp/vxbot-main")
    from pathlib import Path
    from vxbot.agent.tools.basic import write_file

    # 造一个不可写目录模拟 PermissionError
    ro = tmp_path / "ro"
    ro.mkdir()
    os.chmod(ro, 0o500)
    try:
        out = write_file(str(ro / "x.txt"), "hello", workdir=tmp_path)
    finally:
        os.chmod(ro, 0o700)
    assert "写入失败" in out
    assert "Permission" in out or "denied" in out.lower()
