"""消息总线：进程内异步事件分发 + 统一事件信封 + 插件注册。

- 内核自研精简 EventEmitter（去 pyee 依赖）：on/once/off/emit/wait_for_complete/error；
- EventEnvelope 统一事件元数据（source/topic/target/reply_to/correlation_id）；
- EventBackend Protocol：进程内实现，未来可换 NATS/MQTT；
- BusPlugin 基类：插件自描述订阅 topic，显式 register，支持配置驱动动态加载。

事件分层（持久化策略见 events.py）：
- 事实层 im.message / agent.result：同步写 events.db；
- 状态层 task_started/completed/compacted/error：同步写；
- 流式层 agent.progress：只走内存，不落库。
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, runtime_checkable
from uuid import uuid4

logger = logging.getLogger(__name__)

TOPIC_IM_MESSAGE = "im.message"  # 载荷 InboundMessage：用户/外部消息进 Agent
TOPIC_AGENT_PROGRESS = "agent.progress"  # 流式进度（不落库）
TOPIC_AGENT_RESULT = "agent.result"  # 任务终态（事实层，落库）
# 状态层（落库）
TOPIC_TASK_STARTED = "task.started"
TOPIC_TASK_COMPLETED = "task.completed"
TOPIC_TASK_ERROR = "task.error"
TOPIC_COMPACTED = "context.compacted"
TOPIC_OUTBOUND = "outbound"  # 出站：按 target 路由到渠道插件

# 流式层 topic 前缀：publish 时自动判为不落库
STREAM_TOPICS = (TOPIC_AGENT_PROGRESS,)


def new_event_id() -> str:
    return uuid4().hex


@dataclass
class EventEnvelope:
    """统一事件信封：每条事件都必须带来源/主题/目标/关联 ID。"""

    topic: str
    payload: Any
    source: str = ""  # 来源插件/渠道（wecom / scheduler / agent）
    target: str = ""  # 目标 topic 或渠道标识（出站路由）
    reply_to: str = ""  # 回复 topic（可选，请求-回复用）
    correlation_id: str = field(default_factory=new_event_id)  # 贯穿一次任务
    scope: str = ""  # 会话 scope（审计/检索）
    event_id: str = field(default_factory=new_event_id)
    ts: float = field(default_factory=lambda: asyncio.get_running_loop().time() if _has_loop() else 0.0)


def _has_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


@dataclass
class Event:
    """兼容旧 API 的轻量事件：topic + payload，可选信封元数据。"""

    topic: str
    payload: Any
    envelope: EventEnvelope | None = None


class _AsyncEmitter:
    """精简异步事件发射器：对齐 pyee 的 on/once/off/emit/wait_for_complete/error 语义。"""

    def __init__(self) -> None:
        self._handlers: dict[str, list[Callable[..., Any]]] = {}
        self._pending: set[asyncio.Task[Any]] = set()

    def on(self, topic: str, handler: Callable[..., Any]) -> None:
        self._handlers.setdefault(topic, []).append(handler)

    def once(self, topic: str, handler: Callable[..., Any]) -> None:
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            self.off(topic, wrapper)
            return handler(*args, **kwargs)

        wrapper.__name__ = getattr(handler, "__name__", "once_handler")
        self.on(topic, wrapper)

    def off(self, topic: str, handler: Callable[..., Any]) -> None:
        handlers = self._handlers.get(topic)
        if handlers is not None and handler in handlers:
            handlers.remove(handler)
            if not handlers:
                self._handlers.pop(topic, None)

    def emit(self, topic: str, *args: Any) -> bool:
        handlers = list(self._handlers.get(topic, ()))
        if not handlers:
            return False
        for handler in handlers:
            self._invoke(handler, *args)
        return True

    def _invoke(self, handler: Callable[..., Any], *args: Any) -> None:
        try:
            result = handler(*args)
        except Exception as exc:
            self._emit_error(exc)
            return
        if asyncio.iscoroutine(result):
            try:
                task = asyncio.get_running_loop().create_task(result)
            except RuntimeError:  # pragma: no cover - 无事件循环时同步 handler 才可调用
                result.close()
                self._emit_error(RuntimeError("async handler 在无事件循环下被调用"))
                return
            self._pending.add(task)
            task.add_done_callback(self._on_done)

    def _on_done(self, task: asyncio.Task[Any]) -> None:
        self._pending.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self._emit_error(exc)

    def _emit_error(self, exc: Exception) -> None:
        for handler in list(self._handlers.get("error", ())):
            try:
                handler(exc)
            except Exception:  # pragma: no cover - error handler 自身异常不能递归
                logger.exception("error handler 异常")

    async def wait_for_complete(self) -> None:
        """等待全部在途 handler（含嵌套 emit 产生的任务）完成。"""
        while self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)


@runtime_checkable
class EventBackend(Protocol):
    """事件后端协议：进程内 / NATS / MQTT 均可实现。可靠性语义由 backend 自己负责。"""

    async def publish(self, envelope: EventEnvelope) -> bool: ...
    def subscribe(self, topic: str, handler: Callable[..., Any]) -> None: ...
    def unsubscribe(self, topic: str, handler: Callable[..., Any]) -> None: ...
    async def drain(self) -> None: ...


class InProcessBackend:
    """进程内后端：基于精简 EventEmitter，emit 同步不阻塞。"""

    def __init__(self) -> None:
        self._emitter = _AsyncEmitter()

    async def publish(self, envelope: EventEnvelope) -> bool:
        return self._emitter.emit(envelope.topic, envelope)

    def subscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.on(topic, handler)

    def unsubscribe(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.off(topic, handler)

    async def drain(self) -> None:
        await self._emitter.wait_for_complete()


class BusPlugin:
    """插件基类：自描述订阅 topic，显式注册到 EventBus。"""

    name: str = ""
    topics: tuple[str, ...] = ()
    core: bool = False  # 核心插件：加载失败应致命

    def __init__(self, bus: "EventBus") -> None:
        self.bus = bus

    def attach(self) -> None:
        for topic in self.topics:
            self.bus.on(topic, self.handle)

    def detach(self) -> None:
        for topic in self.topics:
            self.bus.off(topic, self.handle)

    async def handle(self, envelope: EventEnvelope) -> None:
        """默认无操作，子类按 topic 分发。"""

    async def start(self) -> None:
        """插件启动（可选覆盖）。"""

    async def stop(self) -> None:
        """插件停止（可选覆盖）。"""


class EventBus:
    """统一事件总线：兼容旧 MessageBus API + 新 Envelope/Plugin 能力。"""

    def __init__(self, backend: EventBackend | None = None) -> None:
        self._emitter = _AsyncEmitter()  # 兼容层：旧 emit(topic, payload) 直接投递 payload
        self._emitter.on("error", self._on_error)
        self.backend = backend or InProcessBackend()
        self._plugins: dict[str, BusPlugin] = {}
        self._store: Any = None  # EventStore，由 register_store 注入

    @staticmethod
    def _on_error(exc: Exception) -> None:
        logger.error(f"消息总线 handler 异常：{type(exc).__name__}: {exc}")

    # -- 兼容旧 API -------------------------------------------------------
    def on(self, topic: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._emitter.on(topic, handler)
        return handler

    def once(self, topic: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        self._emitter.once(topic, handler)
        return handler

    def off(self, topic: str, handler: Callable[..., Any]) -> None:
        self._emitter.off(topic, handler)

    def emit(self, topic: str, payload: Any) -> bool:
        return self._emitter.emit(topic, payload)

    async def drain(self) -> None:
        await self._emitter.wait_for_complete()
        await self.backend.drain()

    # -- 新 API：Envelope -------------------------------------------------
    async def publish(self, envelope: EventEnvelope) -> bool:
        """发布信封：记录事实/状态层事件，再投递给订阅者。

        兼容层：envelope 直接走 _emitter（与 on/emit 同一套 handlers），
        同时经 backend.publish 供未来外部 backend 扩展。进程内 backend 的
        handler 由 _emitter 覆盖，避免双投递。
        """
        if self._store is not None and envelope.topic not in STREAM_TOPICS:
            await self._store.record(envelope) if asyncio.iscoroutinefunction(
                self._store.record
            ) else self._store.record(envelope)
        delivered = self._emitter.emit(envelope.topic, envelope)
        if not isinstance(self.backend, InProcessBackend):
            await self.backend.publish(envelope)
        return delivered

    def register_store(self, store: Any) -> None:
        self._store = store

    @property
    def store(self) -> Any:
        return self._store

    # -- 插件管理 ---------------------------------------------------------
    def register(self, plugin: BusPlugin) -> None:
        if plugin.name in self._plugins:
            raise ValueError(f"插件已注册：{plugin.name}")
        plugin.attach()
        self._plugins[plugin.name] = plugin

    def unregister(self, name: str) -> None:
        plugin = self._plugins.pop(name, None)
        if plugin is not None:
            plugin.detach()

    async def reload_plugin(self, spec: str, plugin_name: str = "", **kwargs: Any) -> BusPlugin:
        """热插拔：停旧插件 → 卸载 → 按 spec 重新加载并启动。

        plugin_name 指定要替换的旧插件名；缺省用 spec 的模块末段推断。
        """
        old_name = plugin_name or spec.partition(":")[0].rsplit(".", 1)[-1]
        old = self._plugins.get(old_name)
        if old is not None:
            await old.stop()
            self.unregister(old_name)
        plugin = self.load_plugin(spec, **kwargs)
        await plugin.start()
        return plugin

    def load_plugin(self, spec: str, **kwargs: Any) -> BusPlugin:
        """配置驱动动态加载：spec = 'module.path:ClassName'。"""
        module_path, _, cls_name = spec.partition(":")
        if not module_path or not cls_name:
            raise ValueError(f"插件 spec 格式错误（应为 module:Class）：{spec}")
        cls = getattr(importlib.import_module(module_path), cls_name)
        plugin = cls(self, **kwargs)
        if not isinstance(plugin, BusPlugin):
            raise TypeError(f"插件类必须继承 BusPlugin：{spec}")
        self.register(plugin)
        return plugin

    async def start_plugins(self) -> None:
        for plugin in self._plugins.values():
            await plugin.start()

    async def stop_plugins(self) -> None:
        for plugin in reversed(list(self._plugins.values())):
            await plugin.stop()


MessageBus = EventBus  # 向后兼容别名
