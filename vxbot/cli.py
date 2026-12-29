"""CLI 入口：常驻服务与一次性任务。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
import traceback
from pathlib import Path

from .agent.core import run_agent
from .bus import MessageBus
from .config import CONFIG_NAME, config_from_config_json, load_config, read_config_json
from .util import normalize_log_level, setup_logging

logger = logging.getLogger(__name__)


def read_task(argv: list[str]) -> str:  # pragma: no cover - TTY/stdin 读取
    if argv:
        return " ".join(argv).strip()
    if sys.stdin.isatty():
        return input("任务> ").strip()
    return sys.stdin.read().strip()


async def supervise(name: str, factory) -> None:  # pragma: no cover - 常驻重启循环
    """常驻任务失败后指数退避重启，一个 job 挂掉不会拖垮另一个。"""
    delay = 1
    while True:
        started = time.monotonic()
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"{name} 异常退出：{type(exc).__name__}: {exc}")
        else:
            if time.monotonic() - started >= 60:
                delay = 1
        logger.info(f"{name} 将在 {delay}s 后重启")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


def build_plugins(cfg, bus) -> None:
    """唯一装配路径（issue #67）：gateway 总线 + codemode，无模式开关、无遗留分叉。

    - `OutboundDispatcher` 必须先于企微桥注册：企微 sender 注册到它上面，注册晚了
      定时任务/一次性任务的 outbound 结果会被静默丢弃（issue #30 根因）；
    - `WeComBridge` 承担 SDK 长连接（serve 里 supervise）并作为 gateway 的
      sender / im_factory；
    - `SchedulerPlugin` 承担 `schedule_job` 工具落地的定时任务（events.db）；
    - `GatewayRuntime` 是唯一消息入口：AgentRunner 消费 `im.message`。
    """
    from .bus.events import EventStore
    from .gateway.bootstrap import build_gateway_runtime
    from .im.wecom.bridge import WeComBridge
    from .plugins import OutboundDispatcher
    from .plugins.scheduler import SchedulerPlugin

    dispatcher = OutboundDispatcher(bus)
    bus.register(dispatcher)

    from .agent.core import run_agent
    from .bus import EventEnvelope as _Envelope
    from .plugins.scheduler import resolve_target

    workdir = Path(getattr(cfg, "workdir", ".") or ".")
    state_dir = Path(getattr(cfg, "state_dir", ".") or ".")
    event_store = EventStore(state_dir / "events.db")
    bus.register_store(event_store)  # 让 scheduled_job.executed 等审计事件真正落盘

    async def _scheduled_prompt(prompt: str, job) -> None:
        # steer 模式注入 target 指定的既有会话（就是创建任务时的聊天 scope），
        # prompt 模式每任务独立 scheduler:<job.id> 会话，互不污染。
        scope = job.target if job.mode == "steer" and job.target else f"scheduler:{job.id}"
        result = await run_agent(prompt, cfg, scope=scope)
        await bus.publish(
            _Envelope(
                topic="outbound",
                payload=result,
                source="scheduler",
                target=resolve_target(bus, job.target),
                scope=job.target,
            )
        )

    bus.register(SchedulerPlugin(bus, workdir=workdir, store=event_store, on_prompt=_scheduled_prompt))

    bridge = None
    if getattr(cfg, "wecom_bot_id", "") and getattr(cfg, "wecom_secret", ""):
        bridge = WeComBridge(cfg, bus)
        dispatcher.register_channel("wecom", bridge.send_text)
        dispatcher.register_channel("wecom:chat", bridge.send_text)
        bus.wecom_bridge = bridge

    bus.gateway = build_gateway_runtime(
        cfg,
        bus,
        sender=bridge.send_text if bridge is not None else None,
        im_factory=bridge.channel_for if bridge is not None else None,
    )
    logger.info(
        f"启动形态：gateway + codemode（唯一运行形态）；出站渠道={sorted(getattr(dispatcher, '_channels', {}).keys())}"
    )


async def serve(cfg) -> None:  # pragma: no cover - 常驻服务入口
    """运行常驻服务：gateway 内核接管全部消息，企微桥提供长连接。"""
    bus = MessageBus()
    build_plugins(cfg, bus)
    runtime = bus.gateway
    bridge = getattr(bus, "wecom_bridge", None)
    await bus.start_plugins()
    await runtime.start()
    try:
        if bridge is not None:
            await supervise("企微长连接", bridge.run)
        else:
            # 未配置企微：由 gateway 内核与其它渠道插件驱动，保持事件循环运行
            await asyncio.Event().wait()
    finally:
        await runtime.stop()
        await bus.stop_plugins()
        await bus.drain()


def _force_exit(code: int) -> None:  # pragma: no cover - os._exit 会杀死测试进程
    """跳过线程池 / atexit 等待直接退出（Ctrl+C 兜底）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def _run_service(coro) -> None:
    """运行服务协程；Ctrl+C 时先取消任务做清理，然后立即强制退出。

    asyncio.run 关闭时会等待线程池收尾（最长 300 秒）并触发异步生成器关闭噪音，
    故不用 asyncio.run，改为自管事件循环 + 取消任务后直接退出。
    非 Ctrl+C 的异常必须打出来：否则进程会静默 0 退出，只剩「卡死」现象。
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(coro)
    code = 0
    try:
        loop.run_until_complete(task)
    except KeyboardInterrupt:
        logger.info("收到 Ctrl+C，正在停止…")
    except BaseException as exc:  # noqa: BLE001 - 退出路径要把真实原因打出来  # pragma: no cover - 非 Ctrl+C 异常退出
        code = 1
        logger.error(f"服务异常退出：{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if not task.done():
            task.cancel()
        try:
            loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
        except BaseException:  # pragma: no cover - 清理阶段再次 Ctrl+C
            pass  # 清理阶段再次 Ctrl+C 也直接退出
        loop.close()
        logger.info("已手动停止" if code == 0 else "服务已退出（异常）")
        _force_exit(code)


USAGE = """vxbot：OpenAI 兼容接口 + bash 工具 + 企业微信智能机器人长连接

用法：
  vxbot init [--workspace DIR] [--config PATH] [--force]
                                    交互式初始化：进入主菜单，分项配置 Provider（大模型）、
                                    Channel（企业微信/插件/事件后端）、Workspace（Agent 通用设置），
                                    可随时查看配置或完成退出；每项配置后立即保存
                                    （--force 让子项默认重新绑定；--config 指定配置文件，默认 <workspace>/config.json）
  vxbot [--workspace DIR] [--config PATH] [--log-level LEVEL]   常驻服务（config.json 优先，否则环境变量）
  vxbot [--workspace DIR] --once "任务" [--log-level LEVEL]      一次性执行任务
  vxbot serve                           常驻服务的兼容别名（等价于不带子命令的 vxbot）
  vxbot gateway status                    查看 gateway 内核/心跳/token 状态
  vxbot gateway token add NAME [--targets A,B] [--ops A,B] [--ttl S]
                                          签发 token（明文仅显示一次，文件仅存 SHA-256 摘要）
  vxbot gateway token list|revoke NAME     列出元数据 / 吊销 token
  vxbot --help                              显示本帮助

config.json 结构见 README；未提供 config.json 时从环境变量读取（OPENAI_API_KEY 等）。"""


def _dispatch_gateway(argv: list[str]) -> int | None:
    """提前拦截 `vxbot [全局选项] gateway ...`，避免顶层 argparse 吞掉子命令选项。"""
    if "gateway" not in argv:
        return None
    idx = argv.index("gateway")
    from .gateway.cli import cmd_gateway

    prefix_parser = argparse.ArgumentParser(prog="vxbot", add_help=False)
    prefix_parser.add_argument("--workspace", default=".")
    prefix_parser.add_argument("--config", default=None)
    prefix = prefix_parser.parse_known_args(argv[:idx])[0]
    workspace = Path(prefix.workspace).expanduser().resolve()
    config_path = Path(prefix.config).expanduser().resolve() if prefix.config else workspace / CONFIG_NAME
    data = read_config_json(config_path)
    cfg = config_from_config_json(data, workspace) if data else load_config()
    setup_logging(
        normalize_log_level(getattr(cfg, "log_level", "INFO")),
        log_dir=Path(cfg.state_dir) / "logs",
    )
    return cmd_gateway(argv[idx + 1 :], cfg=cfg)


def main() -> None:  # pragma: no cover - CLI 入口分发，覆盖由子命令测试与 code review 承担
    argv = sys.argv[1:]
    if argv and argv[0] == "init":
        # 先派发 init：-h/--help 与 --config/--force 由它的 parser 处理，顶层拦截会吞掉子命令帮助
        from .init_wizard import cmd_init

        try:
            raise SystemExit(cmd_init(argv[1:]))
        except KeyboardInterrupt:
            raise SystemExit("\n已取消")
    if any(arg in ("-h", "--help") for arg in argv):
        print(USAGE)
        return
    if argv and argv[0] == "serve":
        argv = argv[1:]  # serve 是常驻服务的兼容别名，0.3.0 起可省略
    once = "--once" in argv
    argv = [arg for arg in argv if arg != "--once"]
    gateway_code = _dispatch_gateway(argv)
    if gateway_code is not None:
        raise SystemExit(gateway_code)
    parser = argparse.ArgumentParser(prog="vxbot", add_help=False)
    parser.add_argument("--workspace", default=".", help="workspace 目录（默认当前目录）")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 <workspace>/config.json）")
    parser.add_argument("--log-level", default=None, help="日志级别 DEBUG/INFO/WARNING/ERROR（默认 INFO）")
    parser.add_argument("task", nargs="*", help="任务描述（仅 --once 使用）")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve() if args.config else workspace / CONFIG_NAME
    data = read_config_json(config_path)
    cfg = config_from_config_json(data, workspace) if data else load_config()
    setup_logging(
        normalize_log_level(args.log_level or getattr(cfg, "log_level", "INFO")),
        log_dir=Path(cfg.state_dir) / "logs",
    )

    if once:
        task = read_task(args.task)
        if not task:
            raise SystemExit("请提供任务：vxbot --once '任务描述'")
        print(asyncio.run(run_agent(task, cfg)))
        return
    if args.task:
        raise SystemExit("常驻模式不接受任务参数；一次性任务请用 --once '任务描述'")

    logger.info(f"vxbot 启动：config={config_path}, workspace={workspace}")
    _run_service(serve(cfg))
