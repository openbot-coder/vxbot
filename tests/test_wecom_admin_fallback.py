"""issue #30 验收：wecom.admin_userid 配置链修复 + send_text 回退链 + dispatcher 错误留痕。"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from vxbot.bus import EventBus, EventEnvelope
from vxbot.config import config_from_config_json

# ── 验收 1：config.json 的 wecom.admin_userid 能加载进 Config.wecom_admin_userid ──


def test_config_loads_wecom_admin_userid(tmp_path, monkeypatch):
    data = {
        "provider": {"provider_name": "openai", "api_key": "sk", "model": "m"},
        "wecom": {"bot_id": "ww1", "secret": "s", "admin_userid": "  boss01  ", "allow_from": "boss01"},
        "agent": {"max_steps": 10},
    }
    cfg = config_from_config_json(data, tmp_path)
    assert cfg.wecom_admin_userid == "boss01"  # 去空白，不再永远为空（修复前恒空串）

    # config.json 未写时：WECOM_ADMIN_USERID 环境变量兜底
    data2 = {**data, "wecom": {"bot_id": "ww1", "secret": "s"}}
    monkeypatch.setenv("WECOM_ADMIN_USERID", "env-admin")
    cfg2 = config_from_config_json(data2, tmp_path)
    assert cfg2.wecom_admin_userid == "env-admin"

    # 两者都无 → 空串（回退链继续走 allow_from 唯一项）
    monkeypatch.delenv("WECOM_ADMIN_USERID", raising=False)
    assert config_from_config_json(data2, tmp_path).wecom_admin_userid == ""

    # config.json 优先于环境变量
    monkeypatch.setenv("WECOM_ADMIN_USERID", "env-admin")
    assert config_from_config_json(data, tmp_path).wecom_admin_userid == "boss01"


# ── 验收 2：send_text 无 chatid 时按回退链选目标；无目标显式报错 ──


class _FakeBridge:
    """假 bridge：记录 _send_proactive 调用，返回可配置的成败。"""

    def __init__(self, cfg, ok: bool = True) -> None:
        self.cfg = cfg
        self.ok = ok
        self.sent: list[tuple[str, dict]] = []

    async def _send_proactive(self, chatid: str, body: dict) -> bool:
        self.sent.append((chatid, body))
        return self.ok


def _make_bridge(cfg, ok: bool = True):
    """出站 sender 现在住在 WeComBridge（遗留 WeComPlugin 已删除）：用假发送替换 _send_proactive。"""
    from vxbot.im.wecom.bridge import WeComBridge

    bridge = object.__new__(WeComBridge)
    bridge.cfg = cfg
    fake = _FakeBridge(cfg, ok)
    bridge._send_proactive = fake._send_proactive
    return bridge, fake


def _wecom_cfg(tmp_path, **overrides):
    base = dict(
        wecom_bot_id="bot",
        wecom_secret="sec",
        wecom_ws_url="wss://x",
        wecom_heartbeat=30,
        wecom_reconnect_delay=5,
        wecom_max_concurrency=2,
        state_dir=tmp_path,
        wecom_bot_name="vxbot",
        wecom_allow_from="*",
        wecom_admin_userid="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_send_text_falls_back_to_admin_userid(tmp_path):
    """无显式 chatid：优先用 Config.wecom_admin_userid（兜底投递目标）。"""
    cfg = _wecom_cfg(tmp_path, wecom_admin_userid="boss01")
    bridge, fake = _make_bridge(cfg)
    out = asyncio.run(bridge.send_text("定时提醒"))
    assert out == "已发送到企微"
    assert fake.sent == [("boss01", {"msgtype": "markdown", "markdown": {"content": "定时提醒"}})]


def test_send_text_falls_back_to_single_allow_from(tmp_path):
    """admin_userid 为空：allow_from 白名单唯一项作为兜底目标。"""
    cfg = _wecom_cfg(tmp_path, wecom_allow_from="only-user")
    bridge, fake = _make_bridge(cfg)
    out = asyncio.run(bridge.send_text("hi"))
    assert out == "已发送到企微"
    assert fake.sent[0][0] == "only-user"
    # 多项 / 含 * / 空白项都不构成「唯一项」
    for allow in ("a,b", "*", "a, *", ""):
        cfg2 = _wecom_cfg(tmp_path, wecom_allow_from=allow)
        bridge2, fake2 = _make_bridge(cfg2)
        out2 = asyncio.run(bridge2.send_text("hi"))
        assert "错误：缺少企微发送目标" in out2 and "admin_userid" in out2
        assert fake2.sent == []


def test_send_text_explicit_chatid_wins(tmp_path):
    """显式 chatid 优先于任何兜底目标。"""
    cfg = _wecom_cfg(tmp_path, wecom_admin_userid="boss01", wecom_allow_from="other")
    bridge, fake = _make_bridge(cfg)
    asyncio.run(bridge.send_text("hi", "chat-9"))
    assert fake.sent[0][0] == "chat-9"


def test_send_send_failure_and_no_target_error(tmp_path):
    """发送失败返回失败文案；完全无目标时显式报错（不再静默不发）。"""
    cfg = _wecom_cfg(tmp_path, wecom_admin_userid="boss01")
    bridge, fake = _make_bridge(cfg, ok=False)
    assert asyncio.run(bridge.send_text("hi")) == "企微发送失败"

    empty_cfg = _wecom_cfg(tmp_path)
    bridge2, _ = _make_bridge(empty_cfg)
    out = asyncio.run(bridge2.send_text("hi"))
    assert "错误：缺少企微发送目标" in out and "allow_from" in out


# ── dispatcher 对 sender 返回的错误文案记 warning（不再静默丢弃）──


def test_dispatcher_warns_on_sender_error_text(caplog):
    async def scenario():
        from vxbot.plugins import OutboundDispatcher

        bus = EventBus()
        dispatcher = OutboundDispatcher(bus)
        bus.register(dispatcher)

        async def async_err_sender(text, addr=""):
            return "错误：缺少企微发送目标"

        def sync_err_sender(text, addr=""):
            return "错误：SMTP 未配置"

        ok_sender_calls = []

        async def ok_sender(text, addr=""):
            ok_sender_calls.append(text)
            return "已发送到企微"

        dispatcher.register_channel("wecom", async_err_sender)
        dispatcher.register_channel("email", sync_err_sender)
        dispatcher.register_channel("telegram", ok_sender)

        await dispatcher.handle(EventEnvelope(topic="outbound", target="wecom", payload="t1"))
        await dispatcher.handle(EventEnvelope(topic="outbound", target="email", payload="t2"))
        await dispatcher.handle(EventEnvelope(topic="outbound", target="telegram", payload="t3"))
        assert ok_sender_calls == ["t3"]  # 正常路径不受影响

    with caplog.at_level(logging.WARNING):
        asyncio.run(scenario())
    assert "outbound 渠道返回错误（target='wecom'）" in caplog.text
    assert "outbound 渠道返回错误（target='email'）" in caplog.text
    assert caplog.text.count("outbound 渠道返回错误") == 2
