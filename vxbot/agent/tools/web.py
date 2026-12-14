"""联网工具：web_search / web_fetch，基于 primp（可绑定代理）。

web_search 默认抓 cn.bing.com，失败或无结果时回落 DuckDuckGo HTML；
web_fetch 抓 URL 并用 primp 的 text_markdown 转 Markdown。两处都有 SSRF 防护：
只走 http/https、拒绝环回/私网/链路本地/保留地址与云元数据端点。
"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlparse

import primp

SEARCH_ENGINES = ("bing", "duckduckgo")
BING_URL = "https://cn.bing.com/search?q={query}"
DDG_URL = "https://html.duckduckgo.com/html/?q={query}"

_TITLE_RE = re.compile(r"^[ \t]*## \[(.+?)\](?:\[(\d+)\]|\(([^)]+)\))", re.M)
_REF_RE = re.compile(r"^\[(\d+)\]: (.+)$", re.M)
_MD_NOISE_RE = re.compile(r"\*\*|\[\d+\]")


def make_client(proxy: str = "", timeout: int = 30) -> primp.Client:
    """构造 primp 客户端：代理与超时来自配置，伪装 Chrome 降低被拦概率。"""
    return primp.Client(proxy=proxy or None, timeout=timeout, impersonate="chrome")


def is_safe_url(url: str, allow_local: bool = False) -> tuple[bool, str]:
    """校验目标 URL：协议/主机/IP 段；allow_local 仅用于显式放开的本地调试。"""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "URL 解析失败"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "仅支持 http/https 且必须有主机名"
    if parsed.username or parsed.password:
        return False, "URL 不允许携带凭据"
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost", "metadata.google.internal") or host.endswith(".localhost"):
        if not allow_local or host == "metadata.google.internal":
            return False, f"拒绝访问本地/元数据主机：{host}"
        return True, ""
    # 字面 IP 直接判定，不依赖 DNS（避免 mock/解析差异漏判环回地址）
    try:
        literal = ipaddress.ip_address(host)
        candidates = [literal]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False, f"域名解析失败：{host}"
        candidates = [ipaddress.ip_address(info[4][0]) for info in infos]
    for ip in candidates:
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            if not allow_local:
                return False, f"拒绝访问本地/私网地址：{ip}"
    return True, ""


def parse_search_results(markdown: str, max_results: int) -> list[dict[str, str]]:
    """从搜索页 Markdown 中提取 (title, url, snippet)：兼容 Bing 引用式与 DDG 内联式链接。"""
    refs = {m.group(1): m.group(2).strip() for m in _REF_RE.finditer(markdown)}
    matches = list(_TITLE_RE.finditer(markdown))
    results: list[dict[str, str]] = []
    for i, m in enumerate(matches[:max_results]):
        title = _MD_NOISE_RE.sub("", m.group(1)).strip()
        url = (refs.get(m.group(2) or "") or m.group(3) or "").strip()
        if not url or url.startswith(("#", "javascript:")):
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown)
        snippet = " ".join(markdown[m.end() : end].split())
        snippet = _MD_NOISE_RE.sub("", snippet)[:300]
        results.append({"title": title, "url": url, "snippet": snippet})
    return results


def _search_once(query: str, url_template: str, client: primp.Client) -> list[dict[str, str]]:
    from urllib.parse import quote

    response = client.get(url_template.format(query=quote(query)))
    if response.status_code >= 400:
        return []
    return parse_search_results(response.text_markdown, 10)


def web_search(
    query: str,
    proxy: str = "",
    timeout: int = 30,
    engine: str = "bing",
    max_results: int = 5,
    output_limit: int = 8000,
) -> str:
    """搜索网页：Bing 主、DDG 备，返回标题/URL/摘要。"""
    from ...util import truncate

    if not query.strip():
        return "错误：查询词为空"
    client = make_client(proxy, timeout)
    engines = (engine,) if engine == "duckduckgo" else ("bing", "duckduckgo")
    templates = {"bing": BING_URL, "duckduckgo": DDG_URL}
    results: list[dict[str, str]] = []
    errors: list[str] = []
    for name in engines:
        try:
            results = _search_once(query, templates[name], client)
        except Exception as exc:  # primimp 网络异常 / 解析异常，换引擎再试
            errors.append(f"{name}: {type(exc).__name__}")
        if results:
            break
    if not results:
        return f"搜索失败或无结果：{'；'.join(errors) or '无匹配'}"
    lines = []
    for i, item in enumerate(results[:max_results], 1):
        lines.append(f"{i}. {item['title']}\n   {item['url']}\n   {item['snippet']}")
    return truncate("\n".join(lines), output_limit)


def web_fetch(
    url: str,
    proxy: str = "",
    timeout: int = 30,
    max_bytes: int = 5 * 1024 * 1024,
    max_chars: int = 20000,
    allow_local: bool = False,
    output_limit: int = 8000,
) -> str:
    """抓取 URL 并转 Markdown；带 SSRF、下载字节与内容长度上限。"""
    from ...util import truncate

    safe, reason = is_safe_url(url, allow_local)
    if not safe:
        return f"错误：{reason}"
    try:
        client = make_client(proxy, timeout)
        response = client.get(url)
    except Exception as exc:  # pragma: no cover - 网络错误由测试以假对象覆盖主分支
        return f"抓取失败：{type(exc).__name__}: {exc}"
    if response.status_code >= 400:
        return f"抓取失败：HTTP {response.status_code}：{url}"
    content: Any = response.content
    if len(content) > max_bytes:
        return f"错误：下载内容超过 {max_bytes} 字节上限"
    title_match = re.search(r"<title[^>]*>(.*?)</title>", content.decode("utf-8", "replace"), re.I | re.S)
    markdown = response.text_markdown
    header = f"# {title_match.group(1).strip()}\n\n" if title_match else ""
    return truncate(header + markdown, min(max_chars, output_limit))
