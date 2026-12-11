"""联网工具验收：primp 抓取、Bing/DDG 解析、SSRF 防护与上限。"""

from __future__ import annotations

import socket

import pytest

from vxbot.agent import web_tools as wt


class FakeResponse:
    def __init__(self, markdown: str, status_code: int = 200, content: bytes = b"x"):
        self.text_markdown = markdown
        self.status_code = status_code
        self.content = content


class FakeClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.urls: list[str] = []

    def get(self, url, **kwargs):
        self.urls.append(url)
        if self.error:
            raise self.error
        return self.response


@pytest.fixture()
def fake_client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(wt, "make_client", lambda *a, **kw: client)
    return client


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

   Official docs here.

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
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 80))])
    fake_client.response = FakeResponse("# Hello", content=b"<html><title>My Title</title><body>Hello</body></html>")
    out = wt.web_fetch("https://example.com", max_chars=100, output_limit=100)
    assert "My Title" in out and "Hello" in out

    fake_client.response = FakeResponse("x", status_code=404)
    assert "HTTP 404" in wt.web_fetch("https://example.com")

    fake_client.response = FakeResponse("x", content=b"a" * 100)
    assert "字节上限" in wt.web_fetch("https://example.com", max_bytes=10)

    assert "拒绝" in wt.web_fetch("http://127.0.0.1")
