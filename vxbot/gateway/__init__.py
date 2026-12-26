"""vxbot gateway：插件化消息网关（issue #53）。

P0 地基：GatewayEnvelope 统一信封扩展、GatewayPlugin 插件契约、GatewayKernel
内核（fail-closed 加载 / priority 排序 / 角色校验 / 出口白名单 / 健康聚合 /
token 校验）。存量插件与旧 API 完全不受影响。
"""

from .contract import (
    DEFAULT_PRIORITY,
    TOPIC_GATEWAY_AUDIT,
    TOPIC_PLUGIN_FAILED,
    TOPIC_PLUGIN_STARTED,
    VALID_ROLES,
    GatewayEnvelope,
    GatewayPlugin,
    TokenSpec,
)
from .kernel import GatewayConfigError, GatewayKernel, PluginRecord
from .tasks import (
    KINDS,
    ON_ERROR_CHOICES,
    ON_ERROR_NOTIFY,
    ON_ERROR_SILENT,
    REGISTRY,
    ScheduleSpec,
    ScheduleTaskBase,
    describe_registry,
    load_task,
    register_task,
    run_task_once,
    validate_task_class,
)

__all__ = [
    "DEFAULT_PRIORITY",
    "KINDS",
    "GatewayConfigError",
    "GatewayEnvelope",
    "GatewayKernel",
    "GatewayPlugin",
    "ON_ERROR_CHOICES",
    "ON_ERROR_NOTIFY",
    "ON_ERROR_SILENT",
    "PluginRecord",
    "REGISTRY",
    "ScheduleSpec",
    "ScheduleTaskBase",
    "TokenSpec",
    "TOPIC_GATEWAY_AUDIT",
    "TOPIC_PLUGIN_FAILED",
    "TOPIC_PLUGIN_STARTED",
    "VALID_ROLES",
    "describe_registry",
    "load_task",
    "register_task",
    "run_task_once",
    "validate_task_class",
]
