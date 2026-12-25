"""init 向导：交互式绑定大模型、企业微信（可选）与消息总线插件，写入 config.json。"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import io
import json
import logging
import secrets
import sys
import time
import urllib.request
from pathlib import Path

import qrcode
import questionary
from aibot import WSClient, WSClientOptions
from openai import OpenAI
from rich.panel import Panel
from rich.table import Table

from .config import (
    CONFIG_NAME,
    _normalize_provider_spec,
    read_config_json,
    resolve_provider_fields,
    write_config_json,
)
from .im.wecom.bridge import wecom_text
from .util import CONSOLE, as_dict, normalize_log_level, sdk_logger, setup_logging

logger = logging.getLogger(__name__)

WECOM_QR_GENERATE_URL = "https://work.weixin.qq.com/ai/qc/generate"
WECOM_QR_POLL_URL = "https://work.weixin.qq.com/ai/qc/query_result"
WECOM_QR_TTL = 300
WECOM_QR_POLL_INTERVAL = 3
ADMIN_WAIT_TIMEOUT = 300
VERIFY_CODE_TIMEOUT = 300


def http_get_json(url: str) -> dict:  # pragma: no cover - 真实 HTTP，集成边界
    request = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"企微接口请求失败：{exc}") from exc


def render_qr(url: str) -> str:
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    buffer = io.StringIO()
    qr.print_ascii(out=buffer, invert=True)
    return buffer.getvalue()


def wecom_qr_start(source: str = "vxbot") -> tuple[str, str]:  # pragma: no cover - 企微扫码 HTTP
    """向企微申请扫码会话，返回 (scode, 授权链接)。"""
    plat = {"win32": "2", "linux": "3"}.get(sys.platform, "1")
    body = http_get_json(f"{WECOM_QR_GENERATE_URL}?source={source}&plat={plat}")
    data = as_dict(body.get("data"))
    scode = str(data.get("scode") or "")
    auth_url = str(data.get("auth_url") or "")
    if not scode or not auth_url.startswith("https://work.weixin.qq.com/"):
        raise RuntimeError("企微扫码接口返回数据不完整，请重试")
    return scode, auth_url


def wecom_qr_poll(scode: str) -> dict:  # pragma: no cover - 企微扫码 HTTP
    return as_dict(as_dict(http_get_json(f"{WECOM_QR_POLL_URL}?scode={scode}")).get("data"))


def wecom_scan_bind(timeout: int = WECOM_QR_TTL) -> tuple[str, str]:  # pragma: no cover - 扫码 TTY + HTTP
    """扫码创建并绑定智能机器人，轮询直到拿到 bot_id / secret。"""
    scode, auth_url = wecom_qr_start()
    CONSOLE.print(
        Panel(render_qr(auth_url), title="[bold]企业微信扫码绑定[/]", subtitle="5 分钟内有效", border_style="cyan")
    )
    CONSOLE.print(f"若无法扫码，可在企业微信中打开：[link={auth_url}]{auth_url}[/link]")
    deadline = time.monotonic() + timeout
    with CONSOLE.status("等待扫码…"):
        while time.monotonic() < deadline:
            data = wecom_qr_poll(scode)
            status = str(data.get("status") or "").lower()
            if status == "success":
                info = as_dict(data.get("bot_info"))
                bot_id = str(info.get("botid") or "")
                secret = str(info.get("secret") or "")
                if not bot_id or not secret:
                    raise RuntimeError("企微返回的机器人凭据不完整，请重新运行 init")
                return bot_id, secret
            if status in ("expired", "timeout", "fail", "failed", "error"):
                raise RuntimeError(f"扫码绑定失败（{status}），请重新运行 init")
            time.sleep(WECOM_QR_POLL_INTERVAL)
    raise RuntimeError("扫码绑定超时（5 分钟），请重新运行 init")


def choose_model(models: list[str], raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ValueError("未选择模型")  # pragma: no cover - 空选择防御
    if raw.isdigit() and 1 <= int(raw) <= len(models):
        return models[int(raw) - 1]
    if raw in models:
        return raw
    raise ValueError(f"无效选择：{raw}")


def list_provider_models(api_key: str, base_url: str | None) -> list[str]:  # pragma: no cover - 真实 HTTP
    client = OpenAI(api_key=api_key, base_url=base_url or None, timeout=30.0)
    return sorted({m.id for m in client.models.list().data if getattr(m, "id", None)})


def _is_auth_error(exc: Exception) -> bool:
    """判断模型接口错误是否为认证失败（401/403 等），是则应重新输入 api_key。"""
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return True
    name = type(exc).__name__
    return "Authentication" in name or "Permission" in name


def _ask_text(
    message: str, default: str = "", secret: bool = False, required: bool = False
) -> str:  # pragma: no cover - TTY 交互
    """交互式文本输入（questionary）；不可用时回落内置 input/getpass，Ctrl+C 取消。"""
    while True:
        if sys.stdin.isatty():
            try:
                prompt = questionary.password(message) if secret else questionary.text(message, default=default)
                answer = prompt.ask()
            except KeyboardInterrupt:
                raise
            except Exception:
                answer = (
                    getpass.getpass(f"{message}（可按 Ctrl+C 取消）：")
                    if secret
                    else input(f"{message}（可按 Ctrl+C 取消）：")
                )
        else:
            answer = (
                getpass.getpass(f"{message}（可按 Ctrl+C 取消）：")
                if secret
                else input(f"{message}（可按 Ctrl+C 取消）：")
            )
        if answer is None:
            raise SystemExit("\n已取消")
        answer = str(answer).strip()
        if answer:
            return answer
        if default:
            return default
        if required:
            CONSOLE.print("[yellow]输入不能为空（可按 Ctrl+C 取消）[/]")
            continue
        return ""


async def _ask_text_async(
    message: str, default: str = "", required: bool = False
) -> str:  # pragma: no cover - TTY 交互
    """异步版文本输入（长连接会话内提问），语义同 _ask_text。"""
    while True:
        if sys.stdin.isatty():
            try:
                answer = await questionary.text(message, default=default).ask_async()
            except KeyboardInterrupt:
                raise
            except Exception:
                answer = await asyncio.to_thread(input, f"{message}（可按 Ctrl+C 取消）：")
        else:
            answer = await asyncio.to_thread(input, f"{message}（可按 Ctrl+C 取消）：")
        if answer is None:
            raise SystemExit("\n已取消")
        answer = str(answer).strip()
        if answer:
            return answer
        if default:
            return default
        if required:
            CONSOLE.print("[yellow]输入不能为空（可按 Ctrl+C 取消）[/]")
            continue
        return ""


def _ask_select(message: str, choices: list[str]) -> str:  # pragma: no cover - TTY 交互
    """交互式选择（questionary）；不可用时回落编号/名称输入。"""
    if sys.stdin.isatty():
        try:
            answer = questionary.select(message, choices=choices).ask()
            if answer is None:
                raise SystemExit("\n已取消")
            return answer
        except KeyboardInterrupt:
            raise
        except SystemExit:
            raise
        except Exception:
            pass
    table = Table(title=message)
    table.add_column("#", justify="right", style="cyan")
    table.add_column("模型", style="green")
    for index, name in enumerate(choices, 1):
        table.add_row(str(index), name)
    CONSOLE.print(table)
    while True:
        try:
            return choose_model(choices, input("选择模型（输入编号或模型名，可按 Ctrl+C 取消）："))
        except ValueError as exc:
            CONSOLE.print(f"[yellow]{exc}，请重新选择[/]")


def select_model_interactive(api_key: str, base_url: str | None) -> tuple[str, str]:  # pragma: no cover - TTY + HTTP
    """拉取可用模型供选择，返回 (api_key, model)；认证失败时提示重新输入 api_key。"""
    while True:
        try:
            models = list_provider_models(api_key, base_url)
        except Exception as exc:
            if _is_auth_error(exc):
                CONSOLE.print(f"[red]认证失败：[/]{exc}")
                api_key = _ask_text("api_key 不正确，请重新输入（输入不回显）：", secret=True, required=True)
                continue
            logger.warning(f"获取模型列表失败：{type(exc).__name__}: {exc}")
            model = _ask_text("无法获取模型列表，请直接输入模型名：", required=True)
            return api_key, model
        if not models:
            model = _ask_text("接口未返回模型列表，请直接输入模型名：", required=True)
            return api_key, model
        model = _ask_select("选择模型：", models)
        return api_key, choose_model(models, model)


def prompt_provider() -> dict:  # pragma: no cover - TTY 交互
    """旧单 provider 绑定（保留供测试/兼容）；新配置走 prompt_provider_spec。"""
    provider_name = _ask_text(
        "provider_name（openai / anthropic / google，或任意 OpenAI 兼容端点的标识）：", required=True
    )
    base_url = _ask_text("base_url（OpenAI 兼容接口，如 https://api.openai.com/v1，可留空用官方）：")
    api_key = _ask_text("api_key（输入不回显）：", secret=True, required=True)
    api_key, model = select_model_interactive(api_key, base_url or None)
    return {"provider_name": provider_name, "base_url": base_url, "api_key": api_key, "model": model}


def select_models_interactive(
    api_key: str, base_url: str | None
) -> tuple[str, list[str]]:  # pragma: no cover - TTY 交互向导
    """拉取可用模型供多选，返回 (api_key, models)；认证失败提示重输。

    复用 list_provider_models / _ask_select 的回落语义；多选通过 questionary.checkbox，
    不可用时回落为逗号分隔输入。列表为空时直接手动输入。
    """
    while True:
        try:
            models = list_provider_models(api_key, base_url)
        except Exception as exc:
            if _is_auth_error(exc):
                CONSOLE.print(f"[red]认证失败：[/]{exc}")
                api_key = _ask_text("api_key 不正确，请重新输入（输入不回显）：", secret=True, required=True)
                continue
            logger.warning(f"获取模型列表失败：{type(exc).__name__}: {exc}")
            raw = _ask_text("无法获取模型列表，请直接输入模型名（多个用逗号分隔）：", required=True)
            return api_key, [m.strip() for m in raw.split(",") if m.strip()]
        if not models:
            raw = _ask_text("接口未返回模型列表，请直接输入模型名（多个用逗号分隔）：", required=True)
            return api_key, [m.strip() for m in raw.split(",") if m.strip()]
        selected = _ask_models_multi(models)
        return api_key, selected


def _ask_models_multi(models: list[str]) -> list[str]:  # pragma: no cover - TTY 交互向导
    """多选模型：questionary.checkbox 优先，回落为逗号分隔/编号输入。"""
    if sys.stdin.isatty():
        try:
            answer = questionary.checkbox("选择模型（空格勾选，回车确认）：", choices=models).ask()
            if answer is None:
                raise SystemExit("\n已取消")
            if answer:
                return list(answer)
            # 一个都没勾：允许手动输入
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:
            pass
    table = Table(title="可用模型（输入编号或模型名，逗号分隔可多选）")
    table.add_column("#", justify="right", style="cyan")
    table.add_column("模型", style="green")
    for index, name in enumerate(models, 1):
        table.add_row(str(index), name)
    CONSOLE.print(table)
    while True:
        raw = _ask_text("选择模型（多个用逗号分隔）：", required=True)
        picked: list[str] = []
        for token in raw.split(","):
            token = token.strip()
            if not token:
                continue
            if token.isdigit() and 1 <= int(token) <= len(models):
                picked.append(models[int(token) - 1])
            elif token in models:
                picked.append(token)
            else:
                CONSOLE.print(f"[yellow]忽略无效选择：{token}[/]")
        if picked:
            return list(dict.fromkeys(picked))
        CONSOLE.print("[yellow]至少选一个模型[/]")


def prompt_provider_spec(existing: dict | None = None) -> dict:  # pragma: no cover - TTY 交互
    """交互式构造一个 provider 规格（name/provider_name/base_url/api_key/models）。"""
    existing = existing or {}
    default_name = str(existing.get("name") or "")
    name = _ask_text("provider 别名（唯一标识，英文，如 main/deepseek）：", default=default_name, required=True)
    provider_name = _ask_text(
        "provider_name（openai / anthropic / google 或 OpenAI 兼容端点标识）：",
        default=str(existing.get("provider_name") or "openai"),
        required=True,
    )
    base_url = _ask_text("base_url（OpenAI 兼容接口，可留空用官方）：", default=str(existing.get("base_url") or ""))
    api_key_default = str(existing.get("api_key") or "")
    api_key_hint = "（回车保留当前）" if api_key_default else ""
    api_key = _ask_text(f"api_key（输入不回显{api_key_hint}）：", secret=True)
    if not api_key:
        api_key = api_key_default
    if not api_key:
        raise SystemExit("api_key 不能为空")
    existing_models = [str(m) for m in (existing.get("models") or [])]
    if existing_models:
        CONSOLE.print(f"当前已登记模型：{', '.join(existing_models)}")
        keep = _ask_select("是否保留当前模型列表？", ["保留", "重新选择"])
        if keep == "保留":
            models = existing_models
            return {
                "name": name,
                "provider_name": provider_name,
                "base_url": base_url,
                "api_key": api_key,
                "models": models,
            }
    api_key, models = select_models_interactive(api_key, base_url or None)
    return {"name": name, "provider_name": provider_name, "base_url": base_url, "api_key": api_key, "models": models}


async def _wait_admin(events: asyncio.Queue, timeout: float) -> tuple[str, str]:
    """等待第一个用户消息/入会话事件，返回 (userid, 发送目标)。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:  # pragma: no cover - 超时分支
            raise RuntimeError(
                "等待管理员消息超时（5 分钟）：没有收到企业微信消息。请确认已用管理员账号"
                "在企微中给该机器人发过一条消息（文字即可），然后重新运行 vxbot init。"
            )
        _, body = await asyncio.wait_for(events.get(), timeout=remaining)
        user = str(as_dict(body.get("from")).get("userid") or "")
        if not user:  # pragma: no cover - 无 userid 跳过
            continue
        return user, str(body.get("chatid") or "") or user


async def _safe_send(client: WSClient, target: str, content: str) -> bool:
    """主动发送企微消息（markdown）；回执失败只记日志，不中断 init 流程。"""
    try:
        await client.send_message(target, {"msgtype": "markdown", "markdown": {"content": content}})
        return True
    except Exception as exc:
        logger.warning(f"企微消息发送失败（不影响流程）：{type(exc).__name__}: {exc}")
        return False


async def _ensure_connected(client: WSClient) -> None:
    """建立企微长连接并确认握手成功；失败给出可操作的错误提示。"""
    try:
        await client.connect()
    except Exception as exc:
        raise RuntimeError(f"连接企业微信长连接失败：{type(exc).__name__}: {exc}，请检查网络或代理后重试") from exc
    if not client.is_connected:
        raise RuntimeError("连接企业微信长连接失败（多次重试后仍未连上），请检查网络或代理后重试")


async def _wait_code(client: WSClient, events: asyncio.Queue, code: str, target: str, timeout: float) -> None:
    """等待用户在企微回复与终端一致的验证码。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:  # pragma: no cover - 超时分支
            raise RuntimeError(
                f"验证码确认超时（5 分钟）：未在企微中回复验证码 {code}。请重新运行 vxbot init 获取新的验证码。"
            )
        kind, body = await asyncio.wait_for(events.get(), timeout=remaining)
        if kind != "text":  # pragma: no cover - 非文本事件跳过
            continue
        text = wecom_text(body)
        if not text:  # pragma: no cover - 空文本跳过
            continue
        if text.strip().upper() == code:
            return
        await _safe_send(client, target, "验证码不正确，请重新输入。")


async def wecom_setup_session(bot_id: str, secret: str, default_name: str = "vxbot") -> dict:
    """连接企业微信完成管理员验证、授权范围与机器人命名，返回 admin/allow/name 信息。"""
    client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret, logger=sdk_logger()))
    events: asyncio.Queue = asyncio.Queue()

    def on_text(frame) -> None:
        events.put_nowait(("text", as_dict(frame.get("body"))))

    def on_enter(frame) -> None:
        events.put_nowait(("enter", as_dict(frame.get("body"))))

    def on_error(exc) -> None:
        # 必须注册 error 监听：SDK 的 emit("error") 在无监听时会把异常直接抛出，导致 init 退出
        logger.warning(f"企微连接错误（SDK 自动重连）：{type(exc).__name__}: {exc}")  # pragma: no cover - SDK 错误回调

    def on_kicked(frame) -> None:  # pragma: no cover - 平台事件回调
        CONSOLE.print(
            "[red]警告[/]：检测到另一路连接（同一 bot_id）把本连接顶掉了。"
            "如果有 vxbot serve 正在运行，请先停止它，再重新运行 init。"
        )

    client.on("message.text", on_text)
    client.on("event.enter_chat", on_enter)
    client.on("event.disconnected_event", on_kicked)
    client.on("error", on_error)
    try:
        await _ensure_connected(client)
        CONSOLE.print(
            "[green]已连接企业微信[/]。\n"
            "下一步：在企业微信里找到这个机器人（通讯录/会话列表），进入对话并发送任意一条文字消息"
            "（例如「初始化」）。终端识别到你的 userid 后会显示验证码，届时再在企微里回复该验证码即完成绑定。\n"
            "[dim]若 5 分钟内未收到消息会超时退出，重新运行 vxbot init 即可重试。"
            "消息没被识别通常是发错了机器人，或企微端未开启长连接。[/]"
        )
        admin_userid, target = await _wait_admin(events, ADMIN_WAIT_TIMEOUT)
        CONSOLE.print(f"识别到管理员用户：[bold]{admin_userid}[/]")
        code = secrets.token_hex(3).upper()
        CONSOLE.print(
            Panel(
                f"[bold yellow]{code}[/]",
                title="管理员验证码",
                subtitle="请在企业微信的这个机器人对话里原样回复此验证码（5 分钟内）",
                border_style="yellow",
            )
        )
        await _safe_send(client, target, "请回复验证码以完成管理员绑定（验证码显示在运行 init 的终端上）")
        await _wait_code(client, events, code, target, VERIFY_CODE_TIMEOUT)
        CONSOLE.print("[green]管理员验证通过[/]。")
        bot_name = await _ask_text_async(f"机器人名称（回车默认 {default_name}）：", default=default_name)
        allow_from = await _ask_text_async("允许使用机器人的 userid（逗号分隔；* 允许所有人）：", default=admin_userid)
        await _safe_send(client, target, f"欢迎使用 {bot_name}！配置已完成，直接发送任务即可。")
        return {"admin_userid": admin_userid, "allow_from": allow_from, "bot_name": bot_name}
    finally:
        client.disconnect()


PLUGIN_SPECS = {
    "Telegram": "vxbot.im.telegram:TelegramPlugin",
    "Email": "vxbot.im.email:EmailPlugin",
    "Webhook": "vxbot.im.webhook:WebhookPlugin",
}
PLUGIN_OPTION_KEYS = {
    "Telegram": ("token", "allowed_users"),
    "Email": ("imap_host", "smtp_host", "username", "password"),
    "Webhook": ("port", "path", "token", "host"),
}


def build_plugin_spec(kind: str, options: dict) -> dict:
    """把渠道名 + 参数转成 config.json 的插件条目；未知渠道返回空 spec（不写入）。"""
    spec = PLUGIN_SPECS.get(str(kind).strip())
    if not spec:
        return {}
    keys = PLUGIN_OPTION_KEYS.get(kind, ())
    clean = {k: options[k] for k in keys if str(options.get(k) or "").strip()}
    if kind == "Webhook" and "port" in clean:
        clean["port"] = int(clean["port"])
    return {"spec": spec, "enabled": True, "options": clean}


def prompt_plugins() -> list[dict]:  # pragma: no cover - TTY 交互
    """交互式选择要启用的渠道插件（None/留空 = 不添加）。"""
    CONSOLE.print("可添加额外消息渠道（当前已默认启用企业微信；可稍后在 config.json 手动编辑）。")
    selected = _ask_text("要添加的渠道（逗号分隔：Telegram / Email / Webhook，留空跳过）：")
    result = []
    for raw in str(selected or "").split(","):
        kind = raw.strip()
        if kind not in PLUGIN_SPECS:
            continue
        options = {}
        for key in PLUGIN_OPTION_KEYS[kind]:
            options[key] = _ask_text(f"  {kind} {key}：", secret=(key == "password" or key == "token"))
        spec = build_plugin_spec(kind, options)
        if spec:
            result.append(spec)
    return result


def prompt_event_backend() -> tuple[str, str]:  # pragma: no cover - TTY 交互
    """交互式选择事件后端，返回 (backend, nats_url)。"""
    backend = _ask_select("事件后端：", ["inprocess", "nats"])
    nats_url = ""
    if backend == "nats":
        nats_url = _ask_text("NATS 地址（默认 nats://127.0.0.1:4222）：", default="nats://127.0.0.1:4222")
    return backend, nats_url


# ── 菜单式配置：每个模块可独立进入、配置后立即落盘，再返回主菜单 ──────────

MENU_PROVIDER = "① Provider（多提供商 / 多模型 / 工作模型）"
MENU_CHANNEL = "② Channel（消息渠道：企业微信 / 插件 / 事件后端）"
MENU_WORKSPACE = "③ Workspace（工作区 / Agent 通用设置）"
MENU_VIEW = "④ 查看当前配置"
MENU_DONE = "⑤ 完成并退出"
MENU_CHOICES = [MENU_PROVIDER, MENU_CHANNEL, MENU_WORKSPACE, MENU_VIEW, MENU_DONE]

# Workspace 段可配置项：(config.json 键, 提示, 默认值, 是否整数)
WORKSPACE_FIELDS = [
    ("max_steps", "最大步数", "1000", True),
    ("bash_timeout", "bash 超时秒数", "60", True),
    ("output_limit", "输出上限", "8000", True),
    ("temperature", "温度（0-1）", "0", False),
    ("shell", "shell（auto/bash/cmd/powershell）", "auto", False),
    ("state_dir", "状态目录", "", False),
    ("context_window", "上下文窗口 tokens", "128000", True),
    ("compaction_fraction", "压缩触发阈值（0-1）", "0.85", False),
    ("compaction_target_fraction", "压缩目标比例（0-1）", "0.35", False),
    ("wiki_stale_days", "Wiki 陈旧天数", "90", True),
    ("web_timeout", "联网超时秒数", "30", True),
    ("web_search_engine", "搜索引擎（bing/google）", "bing", False),
    ("subagent_max_steps", "子代理最大步数", "20", True),
]


def _save(config: dict, config_path: Path) -> None:
    """统一落盘入口：任何子流程修改后都立即写入，避免中途退出丢配置。"""
    write_config_json(config_path, config)


PROVIDER_MENU_ITEMS = [
    "① 查看 providers",
    "② 新增 provider",
    "③ 编辑 provider",
    "④ 删除 provider",
    "⑤ 设置工作 provider（active_provider）",
    "⑥ 设置工作模型（active_model）",
    "⑦ 从旧单 provider 配置迁移",
    "返回上级菜单",
]


def _provider_specs(config: dict) -> list[dict]:
    """返回归一化的 providers 规格列表（读新格式；旧格式经 resolve 也会生成一条）。"""
    specs, _ = resolve_provider_fields(config)
    return specs


def _print_provider_table(config: dict) -> None:
    specs, prov = resolve_provider_fields(config)
    table = Table(title="Providers（★ = 当前工作）")
    table.add_column("别名", style="cyan")
    table.add_column("类型", style="green")
    table.add_column("base_url", style="yellow")
    table.add_column("api_key", style="magenta")
    table.add_column("模型", style="white")
    for spec in specs:
        active = "★" if spec["name"] == prov["active_provider"] else ""
        key = spec["api_key"]
        masked = (key[:4] + "*" * max(0, len(key) - 8) + key[-4:]) if len(key) > 8 else ("****" if key else "（空）")
        table.add_row(
            f"{active} {spec['name']}",
            spec["provider_name"],
            spec["base_url"] or "（官方）",
            masked,
            ", ".join(spec["models"]) or "（手动输入）",
        )
    if not specs:
        table.add_row("（无 provider）", "", "", "", "")
    CONSOLE.print(table)
    CONSOLE.print(
        f"当前工作模型：provider=[bold]{prov['active_provider'] or '-'}[/] / model=[bold]{prov['active_model'] or '-'}[/]"
    )


def configure_provider(config: dict, config_path: Path, force: bool = False) -> None:  # pragma: no cover - TTY 交互向导
    """Provider 子菜单：查看/新增/编辑/删除 provider，设置工作 provider 与工作模型。"""

    def save(specs: list[dict], active_provider: str = "", active_model: str = "") -> None:
        config["providers"] = [_normalize_provider_spec(s) for s in specs]
        if active_provider:
            config["active_provider"] = active_provider
        if active_model:
            config["active_model"] = active_model
        _save(config, config_path)

    while True:
        CONSOLE.print("")
        _print_provider_table(config)
        choice = _ask_select("Provider 管理：", PROVIDER_MENU_ITEMS)
        if choice.startswith("返回"):
            return
        specs = _provider_specs(config)
        current_provider = str(config.get("active_provider") or "")
        current_model = str(config.get("active_model") or "")

        if choice.startswith("①"):
            continue  # 表已在循环顶部打印

        if choice.startswith("②"):  # 新增
            spec = prompt_provider_spec()
            normalized = _normalize_provider_spec(spec)
            if any(s["name"] == normalized["name"] for s in specs):
                CONSOLE.print(f"[yellow]别名 {spec['name']} 已存在，未添加[/]")
                continue
            specs.append(spec)
            _, cur = resolve_provider_fields({"providers": specs})
            save(specs, cur["active_provider"], cur["active_model"])
            CONSOLE.print(f"[green]✓[/] 已新增 provider {spec['name']}（{', '.join(spec['models'])}）")
            continue

        if choice.startswith("③"):  # 编辑
            if not specs:
                CONSOLE.print("[yellow]尚无 provider，请先新增[/]")
                continue
            alias = _ask_select("选择要编辑的 provider：", [s["name"] for s in specs])
            old = next(s for s in specs if s["name"] == alias)
            new = prompt_provider_spec(old)
            specs = [new if s["name"] == alias else s for s in specs]
            save(specs, current_provider, current_model)
            CONSOLE.print(f"[green]✓[/] 已更新 provider {new['name']}")
            continue

        if choice.startswith("④"):  # 删除
            if not specs:
                CONSOLE.print("[yellow]尚无 provider[/]")
                continue
            alias = _ask_select("选择要删除的 provider：", [s["name"] for s in specs])
            specs = [s for s in specs if s["name"] != alias]
            next_provider = "" if current_provider == alias else current_provider
            next_model = "" if current_provider == alias else current_model
            save(specs, next_provider, next_model)
            CONSOLE.print(f"[green]✓[/] 已删除 provider {alias}")
            continue

        if choice.startswith("⑤"):  # 设置工作 provider
            if not specs:
                CONSOLE.print("[yellow]尚无 provider[/]")
                continue
            alias = _ask_select("选择工作 provider：", [s["name"] for s in specs])
            target = next(s for s in specs if s["name"] == alias)
            model = target["models"][0] if target["models"] else (current_model if current_provider == alias else "")
            save(specs, alias, model)
            CONSOLE.print(f"[green]✓[/] 工作 provider 已设为 {alias}")
            continue

        if choice.startswith("⑥"):  # 设置工作模型
            if not specs:
                CONSOLE.print("[yellow]尚无 provider[/]")
                continue
            active = current_provider or specs[0]["name"]
            target = next((s for s in specs if s["name"] == active), specs[0])
            models = target["models"]
            if models:
                model = _ask_select(f"选择 {target['name']} 的工作模型：", models)
            else:
                model = _ask_text("输入工作模型名：", required=True)
            save(specs, active, model)
            CONSOLE.print(f"[green]✓[/] 工作模型已设为 {active} / {model}")
            continue

        if choice.startswith("⑦"):  # 迁移旧单 provider
            old = as_dict(config.get("provider"))
            if not old.get("api_key"):
                CONSOLE.print("[yellow]未发现旧单 provider 配置（provider.api_key 为空）[/]")
                continue
            spec = {
                "name": str(old.get("provider_name") or "default"),
                "provider_name": str(old.get("provider_name") or "openai"),
                "base_url": str(old.get("base_url") or ""),
                "api_key": str(old.get("api_key") or ""),
                "models": [str(old["model"])] if old.get("model") else [],
            }
            if any(s["name"] == _normalize_provider_spec(spec)["name"] for s in specs):
                CONSOLE.print("[yellow]该 provider 已在注册表中，无需迁移[/]")
                continue
            specs.append(spec)
            save(specs, spec["name"], str(old.get("model") or ""))
            CONSOLE.print(f"[green]✓[/] 已迁移旧配置为 provider {spec['name']}")


def configure_wecom(config: dict, config_path: Path, force: bool = False) -> None:  # pragma: no cover - TTY 交互向导
    """配置 wecom 段：扫码绑定 + 管理员验证；可选择解绑。"""
    wecom = as_dict(config.get("wecom"))
    bound = wecom.get("bot_id") and wecom.get("secret")
    if bound and not force:
        CONSOLE.print(f"[green]✓[/] 企业微信已绑定：{wecom.get('bot_id')}")
        action = _ask_select("企业微信操作：", ["保持不变", "重新绑定", "解绑"])
        if action == "保持不变":
            return
        if action == "解绑":
            config.pop("wecom", None)
            _save(config, config_path)
            CONSOLE.print("[yellow]已解绑企业微信[/]")
            return

    CONSOLE.print("开始扫码绑定企业微信…")
    bot_id, secret = wecom_scan_bind()
    wecom["bot_id"] = bot_id
    wecom["secret"] = secret
    config["wecom"] = wecom
    _save(config, config_path)
    CONSOLE.print(f"[green]✓[/] 扫码绑定成功：bot_id={bot_id}")

    try:
        info = asyncio.run(wecom_setup_session(bot_id, secret))
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    wecom.update(info)
    wecom.pop("admin_chatid", None)  # 旧字段已由 allow_from 取代
    config["wecom"] = wecom
    _save(config, config_path)
    CONSOLE.print("[green]✓[/] 管理员验证通过，企业微信配置完成")


def configure_plugins(config: dict, config_path: Path, force: bool = False) -> None:  # pragma: no cover - TTY 交互向导
    """配置额外渠道插件（Telegram/Email/Webhook）。"""
    agent = as_dict(config.get("agent"))
    existing = agent.get("plugins") or []
    if existing and not force:
        CONSOLE.print(f"[green]✓[/] 当前已配置 {len(existing)} 个渠道插件")
        if _ask_select("是否重新配置渠道插件？", ["否", "是"]) != "是":
            return
    agent["plugins"] = prompt_plugins()
    config["agent"] = agent
    _save(config, config_path)
    CONSOLE.print(f"[green]✓[/] 渠道插件已保存（{len(agent['plugins'])} 个）")


def configure_event_backend(
    config: dict, config_path: Path, force: bool = False
) -> None:  # pragma: no cover - TTY 交互向导
    """配置消息总线事件后端（inprocess/nats）。"""
    agent = as_dict(config.get("agent"))
    current = str(agent.get("event_backend") or "inprocess")
    if current and not force:
        CONSOLE.print(f"[green]✓[/] 当前事件后端：{current}")
        if _ask_select("是否更换事件后端？", ["否", "是"]) != "是":
            return
    backend, nats_url = prompt_event_backend()
    agent["event_backend"] = backend
    if backend == "nats":
        agent["nats_url"] = nats_url
    config["agent"] = agent
    _save(config, config_path)
    CONSOLE.print(f"[green]✓[/] 事件后端已保存：{backend}")


def configure_channel(config: dict, config_path: Path, force: bool = False) -> None:  # pragma: no cover - TTY 交互向导
    """Channel 菜单：子菜单选择企微 / 插件 / 事件后端。"""
    while True:
        CONSOLE.print("\n[bold]消息渠道配置[/]")
        sub = _ask_select(
            "选择要配置的渠道项：",
            ["企业微信", "渠道插件（Telegram/Email/Webhook）", "事件后端（inprocess/nats）", "返回上级菜单"],
        )
        if sub.startswith("企业微信"):
            configure_wecom(config, config_path, force)
        elif sub.startswith("渠道插件"):
            configure_plugins(config, config_path, force)
        elif sub.startswith("事件后端"):
            configure_event_backend(config, config_path, force)
        else:
            return


def configure_workspace(
    config: dict, config_path: Path, force: bool = False
) -> None:  # pragma: no cover - TTY 交互向导
    """Workspace 菜单：逐项配置 agent 段通用设置，回车保留当前值。"""
    agent = as_dict(config.get("agent"))
    CONSOLE.print("\n[bold]工作区 / Agent 通用设置[/]（直接回车保留当前值）")
    changed = False
    for key, label, default, is_int in WORKSPACE_FIELDS:
        current = str(agent.get(key) or default)
        answer = _ask_text(f"{label}（当前：{current}）：", default=current)
        if answer == current:
            continue
        if is_int:
            try:
                int(answer)
            except ValueError:
                CONSOLE.print(f"[yellow]{label} 必须是整数，已跳过[/]")
                continue
        agent[key] = answer
        changed = True
    if changed:
        config["agent"] = agent
        _save(config, config_path)
        CONSOLE.print("[green]✓[/] 工作区设置已保存")
    else:
        CONSOLE.print("未做修改")


def show_config(config: dict, config_path: Path) -> None:
    """脱敏展示当前配置（api_key / secret / token 打码）。"""
    specs, prov = resolve_provider_fields(config)
    wecom = as_dict(config.get("wecom"))
    agent = as_dict(config.get("agent"))

    def mask(value: object) -> str:
        text = str(value or "")
        if not text:
            return "（未设置）"
        return text[:4] + "*" * max(0, len(text) - 8) + text[-4:] if len(text) > 8 else "****"

    table = Table(title=f"当前配置：{config_path}")
    table.add_column("段", style="cyan")
    table.add_column("键", style="green")
    table.add_column("值", style="yellow")
    rows = [
        ("provider", "providers 数量", len(specs)),
        ("provider", "active_provider", prov["active_provider"] or "（未设置）"),
        ("provider", "active_model", prov["active_model"] or "（未设置）"),
        ("provider", "api_key（活动）", mask(prov["api_key"])),
        ("wecom", "bot_id", wecom.get("bot_id") or "（未绑定）"),
        ("wecom", "secret", mask(wecom.get("secret"))),
        ("wecom", "allow_from", wecom.get("allow_from") or "（拒绝所有人）"),
        ("agent", "event_backend", agent.get("event_backend") or "inprocess"),
        ("agent", "plugins", len(agent.get("plugins") or [])),
        ("agent", "context_window", agent.get("context_window") or "128000"),
    ]
    for section, key, value in rows:
        table.add_row(section, key, str(value))
    CONSOLE.print(table)
    _print_provider_table(config)


def _completion_summary(config: dict, config_path: Path) -> str:
    """生成完成面板文案：显示已绑定项与缺口。"""
    specs, prov = resolve_provider_fields(config)
    wecom = as_dict(config.get("wecom"))
    agent = as_dict(config.get("agent"))
    ready = bool(prov.get("api_key") and prov.get("model"))
    missing = []
    if not ready:
        missing.append("provider（大模型必填）")
    if not (wecom.get("bot_id") and wecom.get("secret")) and not (agent.get("plugins") or []):
        missing.append("channel（企微或渠道插件至少其一，否则服务无消息来源）")
    active = f"{prov['active_provider']} / {prov['active_model']}" if ready else "✗ 未配置"
    lines = [
        f"配置文件：{config_path}",
        f"providers：{len(specs)} 个，工作模型：{active}",
        f"企业微信：{'✓ ' + str(wecom.get('bot_id')) if wecom.get('bot_id') else '未绑定'}",
        f"事件后端：{agent.get('event_backend', 'inprocess')}",
    ]
    if missing:
        lines.append("[yellow]待完成：[/]" + "、".join(missing))
    else:
        lines.append("[green]配置完整，可运行 vxbot 启动服务[/]")
    return "\n".join(lines)


def cmd_init(argv: list[str]) -> int:  # pragma: no cover - TTY 交互向导
    parser = argparse.ArgumentParser(
        prog="vxbot init",
        description="交互式初始化：菜单化配置 Provider / Channel / Workspace，写入 config.json",
    )
    parser.add_argument("--workspace", default=".", help="workspace 目录（默认当前目录）")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 <workspace>/config.json）")
    parser.add_argument("--force", action="store_true", help="强制重新绑定（进入子项时默认走重配流程）")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        raise SystemExit("init 需要在交互式终端中运行")
    workspace = Path(args.workspace).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    config_path = Path(args.config).expanduser().resolve() if args.config else workspace / CONFIG_NAME
    config = read_config_json(config_path)
    agent_cfg = as_dict(config.get("agent"))
    setup_logging(normalize_log_level(str(agent_cfg.get("log_level") or "INFO")))

    CONSOLE.rule("[bold]vxbot init[/]")
    if not config_path.exists():
        CONSOLE.print(f"未找到 {config_path}，将创建新的配置文件。")
        _save(config, config_path)
    if args.force:
        CONSOLE.print("[yellow]--force[/]：进入各子项时默认重新绑定。")

    while True:
        CONSOLE.print("")
        choice = _ask_select("vxbot init 主菜单——请选择要配置的部分：", MENU_CHOICES)
        if choice == MENU_PROVIDER:
            configure_provider(config, config_path, args.force)
        elif choice == MENU_CHANNEL:
            configure_channel(config, config_path, args.force)
        elif choice == MENU_WORKSPACE:
            configure_workspace(config, config_path, args.force)
        elif choice == MENU_VIEW:
            show_config(config, config_path)
        else:  # 完成并退出
            CONSOLE.print(
                Panel(_completion_summary(config, config_path), title="[bold]init 完成[/]", border_style="green")
            )
            return 0
