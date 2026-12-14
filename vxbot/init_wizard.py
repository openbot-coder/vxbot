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

from .config import CONFIG_NAME, read_config_json, write_config_json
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
    provider_name = _ask_text(
        "provider_name（openai / anthropic / google，或任意 OpenAI 兼容端点的标识）：", required=True
    )
    base_url = _ask_text("base_url（OpenAI 兼容接口，如 https://api.openai.com/v1，可留空用官方）：")
    api_key = _ask_text("api_key（输入不回显）：", secret=True, required=True)
    api_key, model = select_model_interactive(api_key, base_url or None)
    return {"provider_name": provider_name, "base_url": base_url, "api_key": api_key, "model": model}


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
    "Webhook": ("port", "path", "token"),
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


def cmd_init(argv: list[str]) -> int:  # pragma: no cover - TTY 交互向导
    parser = argparse.ArgumentParser(
        prog="vxbot init",
        description="初始化 workspace：绑定大模型、可选绑定企业微信、配置消息总线插件（--force 重新绑定并覆盖已有配置）",
    )
    parser.add_argument("--workspace", default=".", help="workspace 目录（默认当前目录）")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 <workspace>/config.json）")
    parser.add_argument("--force", action="store_true", help="重新绑定提供商与企业微信，覆盖已有配置（更新模式）")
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
    if args.force:
        CONSOLE.print("[yellow]--force[/]：将重新绑定并覆盖已有配置。")

    provider = as_dict(config.get("provider"))
    # base_url 可为空（官方 OpenAI）；绑定判定只看 provider_name + api_key
    if provider.get("provider_name") and provider.get("api_key") and not args.force:
        CONSOLE.print(f"[green]✓[/] 大模型提供商已绑定：{provider.get('provider_name')}")
        if not provider.get("model"):
            provider["api_key"], provider["model"] = select_model_interactive(
                str(provider.get("api_key")), str(provider.get("base_url") or "") or None
            )
            config["provider"] = provider
            write_config_json(config_path, config)
    else:
        CONSOLE.print("请输入大模型提供商：" if args.force else "大模型提供商未绑定，请输入：")
        provider = prompt_provider()
        config["provider"] = provider
        write_config_json(config_path, config)
    CONSOLE.print(f"[green]✓[/] 已绑定提供商 {provider['provider_name']}，模型：[bold]{provider['model']}[/]")

    use_wecom = _ask_select("是否绑定企业微信？", ["是", "否"])
    wecom = as_dict(config.get("wecom"))
    if use_wecom == "是":
        if wecom.get("bot_id") and wecom.get("secret") and not args.force:
            CONSOLE.print(f"[green]✓[/] 企业微信已绑定：{wecom.get('bot_id')}")
        else:
            CONSOLE.print("开始扫码绑定企业微信…" if args.force else "企业微信未绑定，开始扫码绑定…")
            bot_id, secret = wecom_scan_bind()
            wecom["bot_id"] = bot_id
            wecom["secret"] = secret
            config["wecom"] = wecom
            write_config_json(config_path, config)
            CONSOLE.print(f"[green]✓[/] 绑定成功：bot_id={bot_id}")

        try:
            info = asyncio.run(wecom_setup_session(str(wecom.get("bot_id")), str(wecom.get("secret"))))
        except (RuntimeError, OSError) as exc:
            raise SystemExit(str(exc)) from exc
        wecom.update(info)
        wecom.pop("admin_chatid", None)  # 旧字段已由 allow_from 取代
        config["wecom"] = wecom
        write_config_json(config_path, config)
    elif args.force:
        config.pop("wecom", None)  # --force 且跳过企微：移除旧绑定
        write_config_json(config_path, config)

    # 消息总线：事件后端 + 渠道插件
    agent = as_dict(config.get("agent"))
    if args.force or not agent.get("event_backend"):
        backend, nats_url = prompt_event_backend()
        agent["event_backend"] = backend
        if backend == "nats":
            agent["nats_url"] = nats_url
    if args.force or not agent.get("plugins"):
        agent["plugins"] = prompt_plugins()
    if agent:
        config["agent"] = agent
        write_config_json(config_path, config)

    CONSOLE.print(
        Panel(
            f"配置完成，已写入 {config_path}\n"
            f"消息渠道：{'企业微信' if use_wecom == '是' else '（未绑定企微，请手动配置其它渠道）'}"
            f"\n事件后端：{agent.get('event_backend', 'inprocess')}",
            border_style="green",
        )
    )
    return 0
