"""Webhook fail-closed 安全验收（issue #25 / 纪要 #37）：

- 无 token 拒绝绑定非环回地址；无 token + 环回仅本机调试并显式告警
- 错误 token 401、正确 token（body 字段或 Webhook-Token/X-Webhook-Token 头）200
- 超限请求体 413；非法 Content-Length / 非法 JSON 400；错误路径 404
- stop 后监听端口可立即重新绑定
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import urllib.error
import urllib.request

import pytest

from vxbot.bus import TOPIC_IM_MESSAGE, EventBus
from vxbot.im.webhook import WebhookPlugin, _is_loopback_host


def _post(port: int, path: str, body: bytes, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
    """向本地 webhook 发 POST，返回 (状态码, 响应体)。"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body, headers=headers or {}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_start_rejects_non_loopback_without_token():
    """验收 #25-1：无 token 时拒绝绑定非环回地址（fail-closed），不留下半初始化状态。"""

    async def scenario():
        bus = EventBus()
        plugin = WebhookPlugin(bus, port=0, token="", host="0.0.0.0")
        with pytest.raises(RuntimeError, match="拒绝绑定非环回"):
            await plugin.start()
        assert plugin._server is None
        await plugin.stop()  # 未启动成功时 stop 必须安全

    asyncio.run(scenario())


def test_loopback_without_token_warns_and_serves(caplog):
    """验收 #25-1：无 token + 环回可启动（本机调试），有显式 warning，请求放行并发布消息。"""

    async def scenario():
        bus = EventBus()
        got = []
        bus.on(TOPIC_IM_MESSAGE, got.append)
        plugin = WebhookPlugin(bus, port=0, path="/hook", token="")
        with caplog.at_level(logging.WARNING):
            await plugin.start()
        port = plugin._server.server_address[1]
        status, body = _post(port, "/hook", json.dumps({"text": "hi", "user": "u1"}).encode())
        await asyncio.sleep(0.1)  # run_coroutine_threadsafe 投递需要事件循环 tick
        await bus.drain()
        await plugin.stop()
        return status, body, got

    status, body, got = asyncio.run(scenario())
    assert status == 200 and body == b"ok"
    assert len(got) == 1 and got[0].payload.text == "hi" and got[0].payload.user == "u1"
    assert "未配置 token" in caplog.text


def test_auth_wrong_token_401_and_right_token_200():
    """验收 #25-1：错误 token（含缺失/头/体两种途径）401；正确 token 200 并发布消息。"""

    async def scenario():
        bus = EventBus()
        got = []
        bus.on(TOPIC_IM_MESSAGE, got.append)
        plugin = WebhookPlugin(bus, port=0, path="/hook", token="s3cret")
        await plugin.start()
        port = plugin._server.server_address[1]
        results = {
            "no_token": _post(port, "/hook", json.dumps({"text": "x"}).encode()),
            "bad_body": _post(port, "/hook", json.dumps({"text": "x", "token": "wrong"}).encode()),
            "bad_header": _post(port, "/hook", json.dumps({"text": "x"}).encode(), {"X-Webhook-Token": "nope"}),
            "ok_body": _post(port, "/hook", json.dumps({"text": "x", "token": "s3cret"}).encode()),
            "ok_header": _post(port, "/hook", json.dumps({"text": "x"}).encode(), {"Webhook-Token": "s3cret"}),
        }
        await asyncio.sleep(0.1)  # run_coroutine_threadsafe 投递需要事件循环 tick
        await bus.drain()
        await plugin.stop()
        return results, got

    results, got = asyncio.run(scenario())
    assert results["no_token"][0] == 401
    assert results["bad_body"][0] == 401
    assert results["bad_header"][0] == 401
    assert results["ok_body"][0] == 200 and results["ok_body"][1] == b"ok"
    assert results["ok_header"][0] == 200
    assert len(got) == 2  # 两次 200 各发布一条 im.message


def test_body_too_large_returns_413():
    """验收 #25-2：超过 max_body_bytes 的请求体返回 413 且不读入内存。"""

    async def scenario():
        bus = EventBus()
        plugin = WebhookPlugin(bus, port=0, path="/hook", token="t", max_body_bytes=8)
        await plugin.start()
        port = plugin._server.server_address[1]
        status, _ = _post(port, "/hook", b"a" * 100)
        await plugin.stop()
        return status

    assert asyncio.run(scenario()) == 413


def test_bad_json_and_bad_content_length_400():
    async def scenario():
        bus = EventBus()
        plugin = WebhookPlugin(bus, port=0, path="/hook", token="t")
        await plugin.start()
        port = plugin._server.server_address[1]
        bad_json = _post(port, "/hook", b"not-json")
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/hook", body=b"x", headers={"Content-Length": "abc"})
        resp = conn.getresponse()
        bad_cl = (resp.status, resp.read())
        conn.close()
        await plugin.stop()
        return bad_json[0], bad_cl[0]

    assert asyncio.run(scenario()) == (400, 400)


def test_wrong_path_404():
    async def scenario():
        bus = EventBus()
        plugin = WebhookPlugin(bus, port=0, path="/hook", token="t")
        await plugin.start()
        port = plugin._server.server_address[1]
        status, _ = _post(port, "/elsewhere", json.dumps({"token": "t"}).encode())
        await plugin.stop()
        return status

    assert asyncio.run(scenario()) == 404


def test_stop_allows_immediate_rebind():
    """验收 #25-2：stop 后（含 server_close）同一端口可立即重新绑定并继续服务。"""

    async def scenario():
        bus = EventBus()
        first = WebhookPlugin(bus, port=0, token="t")
        await first.start()
        port = first._server.server_address[1]
        await first.stop()
        second = WebhookPlugin(bus, port=port, token="t")
        await second.start()  # 端口立即重绑成功
        status, _ = _post(port, "/webhook", json.dumps({"text": "y", "token": "t"}).encode())
        await bus.drain()
        await second.stop()
        return status

    assert asyncio.run(scenario()) == 200


def test_is_loopback_host():
    assert _is_loopback_host("127.0.0.1") is True
    assert _is_loopback_host("localhost") is True
    assert _is_loopback_host("::1") is True
    assert _is_loopback_host("0.0.0.0") is False
    assert _is_loopback_host("8.8.8.8") is False
    assert _is_loopback_host("not-a-host") is False
