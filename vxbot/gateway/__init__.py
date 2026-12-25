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

__all__ = [
    "DEFAULT_PRIORITY",
    "GatewayConfigError",
    "GatewayEnvelope",
    "GatewayKernel",
    "GatewayPlugin",
    "PluginRecord",
    "TokenSpec",
    "TOPIC_GATEWAY_AUDIT",
    "TOPIC_PLUGIN_FAILED",
    "TOPIC_PLUGIN_STARTED",
    "VALID_ROLES",
]
