"""联网工具：web_search / web_fetch，基于 primp（可绑定代理）。

web_search 默认抓 cn.bing.com，失败或无结果时回落 DuckDuckGo HTML；
web_fetch 抓 URL 并用 primp 的 text_markdown 转 Markdown。两处都有 SSRF 防护：
只走 http/https、拒绝环回/私网/链路本地/保留地址与云元数据端点。
web_fetch 额外关闭客户端自动重定向，改为手写逐跳校验（防 302 跳内网/元数据
端点绕过），并对每个域名目标做请求前双重 DNS 解析（缩窄 DNS rebinding 窗口）。
"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import primp

SEARCH_ENGINES = ("bing", "duckduckgo")
BING_URL = "https://cn.bing.com/search?q={query}"
DDG_URL = "https://html.duckduckgo.com/html/?q={query}"

# web_fetch 手动重定向上限：初始请求之外最多跟随 3 跳
MAX_REDIRECT_HOPS = 3
_REDIRECT_CODES = (300, 301, 302, 303, 307, 308)

_TITLE_RE = re.compile(r"^[ \t]*## \[(.+?)\](?:\[(\d+)\]|\(([^)]+)\))", re.M)
_REF_RE = re.compile(r"^\[(\d+)\]: (.+)$", re.M)
_MD_NOISE_RE = re.compile(r"\*\*|\[\d+\]")


def make_client(proxy: str = "", timeout: int = 30, follow_redirects: bool = True) -> primp.Client:
    """构造 primp 客户端：代理与超时来自配置，伪装 Chrome 降低被拦概率。

    follow_redirects 默认 True 供 web_search 使用（目标固定可信）；web_fetch 必须
    显式传 False，改为手动逐跳校验，防止客户端自动 302 跳到内网/元数据端点绕过
    SSRF 防护。
    """
    return primp.Client(
        proxy=proxy or None,
        timeout=timeout,
        impersonate="chrome",
        follow_redirects=follow_redirects,
    )


def _ips_are_safe(ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address], allow_local: bool) -> tuple[bool, str]:
    """判定解析出的 IP 列表是否全部安全（环回/私网/链路本地/保留/组播/未指定地址均拒绝）。"""
    for ip in ips:
        if (
            ip.is_loopback
            or ip.is_private
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            if not allow_local:
                return False, f"拒绝访问本地/私网地址：{ip}"
    return True, ""


def _resolved_ips(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """把主机名解析为 IP 列表；解析失败抛 OSError 由调用方统一处理。"""
    return [ipaddress.ip_address(info[4][0]) for info in socket.getaddrinfo(host, None)]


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
        candidates = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            candidates = _resolved_ips(host)
        except OSError:
            return False, f"域名解析失败：{host}"
    return _ips_are_safe(candidates, allow_local)


def _check_target(url: str, allow_local: bool) -> tuple[bool, str]:
    """发起 HTTP 请求前的完整校验：is_safe_url + 域名目标的双重 DNS 解析比对。

    primp 无法在连接层 pin IP，采用「请求前两次独立解析、任一次解析出私网/环回
    地址即拒绝」收敛 DNS rebinding 窗口：首次解析公网、二次解析私网的切换会在
    发起 HTTP 请求之前被拦截。字面 IP 无需解析，直接放行到 is_safe_url 的判定。
    """
    safe, reason = is_safe_url(url, allow_local)
    if not safe:
        return False, reason
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # 域名目标：两次独立解析均须全部安全才放行
        for _ in range(2):
            try:
                ips = _resolved_ips(host)
            except OSError:
                return False, f"域名解析失败：{host}"
            safe, reason = _ips_are_safe(ips, allow_local)
            if not safe:
                return False, reason
    return True, ""


def _header_value(headers: Any, name: str) -> str:
    """大小写不敏感地读取响应头；headers 为 None 或缺头时返回空串。"""
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return str(value)
    return ""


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
    """抓取 URL 并转 Markdown；带 SSRF、逐跳重定向校验、下载字节与内容长度上限。

    客户端禁用自动重定向，手动最多跟随 MAX_REDIRECT_HOPS 跳：每一跳重新做完整
    SSRF 校验（含双重 DNS 解析），相对 Location 先归一化再校验，任何一跳目标
    不安全即终止并拒绝；字节数上限对每一跳响应都生效。
    """
    from ...util import truncate

    current = url
    hops = 0
    while True:
        safe, reason = _check_target(current, allow_local)
        if not safe:
            return f"错误：{reason}"
        try:
            client = make_client(proxy, timeout, follow_redirects=False)
            response = client.get(current)
        except Exception as exc:  # primp 网络异常 / 连接失败等
            return f"抓取失败：{type(exc).__name__}: {exc}"
        if response.status_code in _REDIRECT_CODES:
            location = _header_value(getattr(response, "headers", None), "location")
            if not location:
                return f"抓取失败：HTTP {response.status_code}（重定向缺少 Location 头）：{current}"
            body: Any = response.content
            if len(body) > max_bytes:
                return f"错误：下载内容超过 {max_bytes} 字节上限"
            if hops >= MAX_REDIRECT_HOPS:
                return f"错误：重定向超过 {MAX_REDIRECT_HOPS} 次上限：{current}"
            next_url = urljoin(current, location)
            safe, reason = is_safe_url(next_url, allow_local)
            if not safe:
                return f"错误：重定向目标被拒绝（第 {hops + 1} 跳 → {next_url}）：{reason}"
            current = next_url
            hops += 1
            continue
        if response.status_code >= 400:
            return f"抓取失败：HTTP {response.status_code}：{current}"
        content: Any = response.content
        if len(content) > max_bytes:
            return f"错误：下载内容超过 {max_bytes} 字节上限"
        title_match = re.search(r"<title[^>]*>(.*?)</title>", content.decode("utf-8", "replace"), re.I | re.S)
        markdown = response.text_markdown
        header = f"# {title_match.group(1).strip()}\n\n" if title_match else ""
        return truncate(header + markdown, min(max_chars, output_limit))
