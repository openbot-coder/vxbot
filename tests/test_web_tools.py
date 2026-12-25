"""联网工具验收：primp 抓取、Bing/DDG 解析、SSRF 防护、重定向逐跳校验与上限。"""

from __future__ import annotations

import socket

import pytest

from vxbot.agent.tools import web as wt


class FakeResponse:
    def __init__(
        self, markdown: str, status_code: int = 200, content: bytes = b"x", headers: dict[str, str] | None = None
    ):
        self.text_markdown = markdown
        self.status_code = status_code
        self.content = content
        self.headers = headers


class FakeClient:
    def __init__(self, response=None, error=None, responses=None):
        self.response = response
        self.error = error
        self.responses = responses  # 可选：按请求次序返回
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        if self.error:
            raise self.error
        if self.responses is not None:
            return self.responses.pop(0)
        return self.response


@pytest.fixture()
def fake_client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(wt, "make_client", lambda *a, **kw: client)
    return client


PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 80))]


def test_is_safe_url(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 80))])
    assert wt.is_safe_url("https://example.com/page") == (True, "")
    assert "仅支持 http/https" in wt.is_safe_url("ftp://example.com")[1]
    assert "凭据" in wt.is_safe_url("https://u:p@example.com")[1]
    assert "元数据" in wt.is_safe_url("http://metadata.google.internal")[1]
    assert "本地" in wt.is_safe_url("http://localhost")[1]
    assert wt.is_safe_url("http://localhost", allow_local=True) == (True, "")

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("127.0.0.1", 80))])
    assert "私网" in wt.is_safe_url("http://example.com")[1]
    assert wt.is_safe_url("http://example.com", allow_local=True) == (True, "")

    def boom(host, port):
        raise OSError("dns fail")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    assert "解析失败" in wt.is_safe_url("http://example.com")[1]


def test_is_safe_url_parse_error(monkeypatch):
    def bad_parse(url):
        raise ValueError("bad")

    monkeypatch.setattr(wt, "urlparse", bad_parse)
    assert "解析失败" in wt.is_safe_url("http://x")[1]


def test_is_safe_url_resolved_ips_are_checked(monkeypatch):
    """域名解析出的全部地址都必须安全：任一解析结果落在私网/保留段即拒绝。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [
            (2, 1, 6, "", ("93.184.216.34", 80)),
            (2, 1, 6, "", ("192.0.2.1", 80)),
            (10, 1, 6, "", ("fc00::1", 80)),
        ],
    )
    assert "私网" in wt.is_safe_url("http://example.com")[1]


def test_make_client_follow_redirects(monkeypatch):
    """make_client 转发 follow_redirects：web_search 默认自动重定向，web_fetch 须传 False。"""
    captured: dict = {}

    class FakePrimpClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(wt.primp, "Client", FakePrimpClient)
    wt.make_client("http://proxy:1", 5, follow_redirects=False)
    assert captured == {"proxy": "http://proxy:1", "timeout": 5, "impersonate": "chrome", "follow_redirects": False}
    captured.clear()
    wt.make_client()
    assert captured == {"proxy": None, "timeout": 30, "impersonate": "chrome", "follow_redirects": True}


BING_MD = """1. [
   python.org
   https://www.python.org
   ][13]

   ## [Welcome to **Python**.org][14]

   The mission of the Python Software Foundation.

2. [
   docs
   https://docs.python.org
   ][16]

   ## [Docs][17]

   Official docs and tutorials.

[13]: https://www.python.org/
[14]: https://www.python.org/
[16]: https://docs.python.org/
[17]: https://docs.python.org/
"""

DDG_MD = "## [Inline Result](https://inline.example)\nSome snippet text.\n"


def test_parse_search_results():
    results = wt.parse_search_results(BING_MD, 10)
    assert len(results) == 2
    assert results[0]["title"] == "Welcome to Python.org"
    assert results[0]["url"] == "https://www.python.org/"
    assert "mission" in results[0]["snippet"]
    inline = wt.parse_search_results(DDG_MD, 10)
    assert inline[0]["url"] == "https://inline.example"


def test_web_search_bing(fake_client):
    fake_client.response = FakeResponse(BING_MD)
    out = wt.web_search("python", max_results=1)
    assert "Welcome to Python.org" in out and "python.org" in out
    assert "cn.bing.com/search" in fake_client.urls[0]


def test_web_search_ddg_fallback_and_engine(fake_client):
    fake_client.response = FakeResponse(DDG_MD)
    out = wt.web_search("x", engine="duckduckgo")
    assert "Inline Result" in out and "html.duckduckgo.com" in fake_client.urls[0]


def test_web_search_errors(fake_client):
    assert "查询词为空" in wt.web_search("   ")
    fake_client.error = RuntimeError("boom")
    out = wt.web_search("x")
    assert "搜索失败" in out and "RuntimeError" in out

    fake_client.error = None
    fake_client.response = FakeResponse("nothing", status_code=500)
    assert "无结果" in wt.web_search("x")

    fake_client.response = FakeResponse("## [t][1]\ntext\n[1]: javascript:void(0)")
    assert "无结果" in wt.web_search("x")


def test_web_fetch(monkeypatch, fake_client):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.response = FakeResponse("# Hello", content=b"<html><title>My Title</title><body>Hello</body></html>")
    out = wt.web_fetch("https://example.com", max_chars=100, output_limit=100)
    assert "My Title" in out and "Hello" in out

    fake_client.response = FakeResponse("x", status_code=404)
    assert "HTTP 404" in wt.web_fetch("https://example.com")

    fake_client.response = FakeResponse("x", content=b"a" * 100)
    assert "字节上限" in wt.web_fetch("https://example.com", max_bytes=10)

    assert "拒绝" in wt.web_fetch("http://127.0.0.1")


def test_web_fetch_literal_ip_no_dns(monkeypatch, fake_client):
    """公网字面 IP 目标无需 DNS 解析即可放行（_check_target 直通分支）。"""
    fake_client.response = FakeResponse("ok")
    assert wt.web_fetch("http://93.184.216.34/") == "ok"
    assert fake_client.urls == ["http://93.184.216.34/"]


def test_web_fetch_network_error(monkeypatch, fake_client):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.error = RuntimeError("conn refused")
    out = wt.web_fetch("https://example.com")
    assert "抓取失败" in out and "RuntimeError" in out


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "file:///etc/passwd",
        "http://localhost/secret",
    ],
)
def test_web_fetch_redirect_rejected(monkeypatch, fake_client, location):
    """验收 #24-1：302 跳到环回/元数据/私网/file:// 均被拒绝，且不发起第二跳请求。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.response = FakeResponse("", status_code=302, headers={"Location": location})
    out = wt.web_fetch("https://public.example.com")
    assert "重定向目标被拒绝" in out, location
    assert len(fake_client.urls) == 1, location  # 仅初始请求，未跟随跳转


def test_web_fetch_redirect_follows(monkeypatch, fake_client):
    """验收 #24-2：合法跨域公网重定向（含 307 与相对 Location 归一化）正常跟随并返回最终内容。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.responses = [
        FakeResponse("", status_code=302, headers={"Location": "https://cdn.example.org/a"}),
        FakeResponse("", status_code=307, headers={"Location": "/final"}),
        FakeResponse("# Done", content=b"<html><title>Final</title></html>"),
    ]
    out = wt.web_fetch("https://example.com/start")
    assert "Final" in out and "Done" in out
    assert fake_client.urls == [
        "https://example.com/start",
        "https://cdn.example.org/a",
        "https://cdn.example.org/final",
    ]


def test_web_fetch_redirect_limit(monkeypatch, fake_client):
    """验收 #24-2：重定向超过 3 跳上限报错，不再发起后续请求。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    loop = FakeResponse("", status_code=302, headers={"Location": "https://example.com/loop"})
    fake_client.responses = [loop] * 5
    out = wt.web_fetch("https://example.com/start")
    assert "重定向超过 3 次上限" in out
    assert len(fake_client.urls) == 4  # 初始 + 3 跳


def test_web_fetch_redirect_missing_location(monkeypatch, fake_client):
    """3xx 但无 Location 头（含 headers 缺失）时明确报错，不盲目跟随。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.response = FakeResponse("", status_code=302)
    out = wt.web_fetch("https://example.com")
    assert "缺少 Location" in out


def test_web_fetch_redirect_body_too_large(monkeypatch, fake_client):
    """验收：字节数上限覆盖重定向响应本身。"""
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: PUBLIC_DNS)
    fake_client.response = FakeResponse(
        "", status_code=301, content=b"a" * 100, headers={"Location": "https://example.com/next"}
    )
    out = wt.web_fetch("https://example.com", max_bytes=10)
    assert "字节上限" in out


def _flip_dns(seq):
    """按调用次序返回预设 getaddrinfo 结果（元素可为 OSError）。"""
    calls = []

    def fake_getaddrinfo(host, port):
        idx = min(len(calls), len(seq) - 1)
        calls.append(host)
        item = seq[idx]
        if isinstance(item, Exception):
            raise item
        return item

    return fake_getaddrinfo


def test_web_fetch_dns_rebinding_intercepted(monkeypatch, fake_client):
    """验收 #24-3：首次解析公网、二次解析私网 → 在发起 HTTP 请求前拦截。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _flip_dns([PUBLIC_DNS, PUBLIC_DNS, [(2, 1, 6, "", ("169.254.169.254", 80))]]),
    )
    fake_client.response = FakeResponse("pwned")
    out = wt.web_fetch("https://example.com")
    assert "拒绝访问本地/私网地址" in out
    assert fake_client.urls == []  # 未发起任何 HTTP 请求


def test_web_fetch_dns_rebinding_first_guard(monkeypatch, fake_client):
    """双重解析的第 1 次即解析出私网同样拦截（is_safe_url 通过后的复检路径）。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _flip_dns([PUBLIC_DNS, [(2, 1, 6, "", ("10.0.0.5", 80))]]),
    )
    out = wt.web_fetch("https://example.com")
    assert "拒绝访问本地/私网地址：10.0.0.5" in out
    assert fake_client.urls == []


def test_web_fetch_dns_guard_failure(monkeypatch, fake_client):
    """双重解析中途 DNS 故障（OSError）按解析失败拒绝。"""
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _flip_dns([PUBLIC_DNS, OSError("dns gone")]),
    )
    out = wt.web_fetch("https://example.com")
    assert "域名解析失败" in out
    assert fake_client.urls == []
