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


def _gateway_im_ready(runtime) -> bool:
    """网关是否已具备安全接管 im.message 的三要素：执行者 + 入站渠道 + 出站凭据。

    三者缺一都不接管（保留遗留 TaskRunnerPlugin）：网关缺执行者时无人处理入站，
    缺入站渠道时 im.message 不会被映射成 meta.gateway=wecom 的标准信封（AgentRunner
    直接忽略），缺 runtime token 时强校验会把入站/出站全拒（fail-closed）。
    这三种情况若仍跳过遗留 TaskRunner，用户消息就会被静默丢弃。
    """
    if runtime is None or "gateway.agent_runner" not in set(runtime.plugin_names):
        return False
    kernel = runtime.kernel
    records = getattr(kernel, "plugins", {}) or {}
    inbound = [
        record.plugin
        for record in records.values()
        if "im.message" in tuple(getattr(record.plugin, "allowed_publish", ()) or ())
    ]
    if not inbound:
        logger.warning(
            "gateway.agent_runner 缺少入站渠道插件（wecom_channel 或 gateway.<channel>）：保留遗留 TaskRunnerPlugin"
        )
        return False
    if getattr(kernel, "enforce_token", False):
        has_runtime_token = any(str(getattr(plugin, "token", "") or "") for plugin in inbound)
        token_count = int(kernel.status().get("token_count", 0) or 0)
        if not has_runtime_token or token_count <= 0:
            logger.warning(
                "gateway 强校验已开启但缺 runtime token 或 token 登记表为空：保留遗留 TaskRunnerPlugin，"
                "避免入站/出站被 fail-closed 拒发导致消息丢失"
            )
            return False
    return True


def build_plugins(cfg, bus) -> None:
    """按配置动态加载插件：core 插件强制，可选插件失败只记日志。

    默认仍加载 WeComPlugin/TaskRunnerPlugin（向后兼容），配置里 `plugins` 可追加
    其它渠道插件（spec='module:Class'）。`gateway` 段启用并由网关插件接管时，
    已加载 gateway.agent_runner 则不再挂载遗留 TaskRunnerPlugin（避免 im.message 双消费）。
    """
    from .im.wecom.plugin import WeComPlugin
    from .plugins import OutboundDispatcher, TaskRunnerPlugin
    from .plugins.scheduler import SchedulerPlugin

    # OutboundDispatcher 必须先于 WeComPlugin 注册：WeComPlugin.__init__ 会立即
    # 向它注册渠道 sender；若 dispatcher 尚未挂到 bus._plugins，注册静默失败，
    # 之后所有 outbound（scheduler notify/steer/prompt 的结果）都会被静默丢弃
    # （2026-12-20「1 分钟后提醒」未送达根因）。
    dispatcher = OutboundDispatcher(bus)
    bus.register(dispatcher)

    has_wecom = bool(getattr(cfg, "wecom_bot_id", "") and getattr(cfg, "wecom_secret", ""))
    wecom = None
    if has_wecom:
        wecom = WeComPlugin(bus, cfg)
        bus.register(wecom)

    from .agent.core import run_agent
    from .bus import EventEnvelope as _Envelope
    from .bus.events import EventStore

    workdir = Path(getattr(cfg, "workdir", ".") or ".")
    state_dir = Path(getattr(cfg, "state_dir", ".") or ".")
    event_store = EventStore(state_dir / "events.db")
    bus.register_store(event_store)  # 让 scheduled_job.executed 等审计事件真正落盘（此前 events.db 一直是空的）

    async def _scheduled_prompt(prompt: str, job) -> None:
        # steer 模式：注入 target 指定的既有会话（就是创建任务时的聊天 scope），
        # agent 带该会话上下文处理、历史写回同一会话；prompt 模式：每任务独立
        # scheduler:<job.id> 会话，互不污染。两者结果都仍走 outbound 发给用户。
        scope = job.target if job.mode == "steer" and job.target else f"scheduler:{job.id}"
        result = await run_agent(prompt, cfg, scope=scope)
        from .plugins.scheduler import resolve_target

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

    # Gateway（issue #53）：默认关闭；启用时复用 WeComPlugin.send_text 作为出口 sender。
    # 必须早于遗留 TaskRunnerPlugin 装配：网关 AgentRunner（listen im.message）接管时
    # 遗留 TaskRunner 不再挂载，否则同一条消息会被两条链路各跑一次 agent（重复回复）。
    # 遗留 SchedulerPlugin 始终保留：定时任务来源（events.db 里的 schedules + 工具层
    # get_current_scheduler）与网关登记制任务互不重叠，去掉会打断 schedule_job 工具。
    from .gateway.bootstrap import build_gateway_runtime

    runtime = build_gateway_runtime(
        cfg,
        bus,
        sender=wecom.send_text if wecom is not None else None,
        im_factory=wecom.bridge.channel_for if wecom is not None else None,
    )
    if runtime is not None:
        bus.gateway = runtime

    if _gateway_im_ready(runtime):
        logger.info("gateway.agent_runner 已接管 im.message：跳过遗留 TaskRunnerPlugin（避免双消费/重复回复）")
    else:
        im_factory = wecom.bridge.channel_for if wecom is not None else None
        bus.register(TaskRunnerPlugin(bus, cfg, im_factory=im_factory))
    logger.info(f"出站渠道注册：{sorted(getattr(dispatcher, '_channels', {}).keys())}")

    for spec_item in getattr(cfg, "plugins", None) or []:
        spec = str(spec_item.get("spec") or "").strip()
        if not spec or not spec_item.get("enabled", True):
            continue
        options = dict(spec_item.get("options") or {})
        try:
            bus.load_plugin(spec, **options)
            logger.info(f"插件已加载：{spec}")
        except Exception as exc:
            logger.error(f"可选插件加载失败（{spec}）：{type(exc).__name__}: {exc}")


async def serve(cfg) -> None:  # pragma: no cover - 常驻服务入口
    """运行常驻服务：有企微则长连接，否则由其它插件驱动，任一渠道收到消息即处理。"""
    bus = MessageBus()
    build_plugins(cfg, bus)
    runtime = getattr(bus, "gateway", None)
    wecom = bus._plugins.get("wecom")
    await bus.start_plugins()
    if runtime is not None:
        await runtime.start()
    try:
        if wecom is not None:
            await supervise("WeCom 长连接", wecom.bridge.run)
        else:
            # 无企微：由其它渠道插件驱动，保持事件循环运行
            await asyncio.Event().wait()
    finally:
        if runtime is not None:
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
