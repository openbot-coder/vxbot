"""init 调整验收：插件 spec 构建（纯函数）。"""

from __future__ import annotations

from vxbot.init_wizard import PLUGIN_SPECS, build_plugin_spec


def test_build_plugin_spec_telegram():
    spec = build_plugin_spec("Telegram", {"token": "123:ABC", "allowed_users": "u1,u2", "junk": "x"})
    assert spec["spec"] == PLUGIN_SPECS["Telegram"]
    assert spec["enabled"] is True
    assert spec["options"] == {"token": "123:ABC", "allowed_users": "u1,u2"}


def test_build_plugin_spec_webhook_port_int():
    spec = build_plugin_spec("Webhook", {"port": "8080", "path": "/hook", "token": "s"})
    assert spec["options"]["port"] == 8080 and isinstance(spec["options"]["port"], int)


def test_build_plugin_spec_email():
    spec = build_plugin_spec("Email", {"imap_host": "imap.x", "smtp_host": "smtp.x", "username": "u", "password": "p"})
    assert set(spec["options"]) == {"imap_host", "smtp_host", "username", "password"}


def test_build_plugin_spec_unknown():
    assert build_plugin_spec("Unknown", {"x": "y"}) == {}


def test_build_plugin_spec_empty_option_dropped():
    spec = build_plugin_spec("Telegram", {"token": "t", "allowed_users": "   "})
    assert spec["options"] == {"token": "t"}
