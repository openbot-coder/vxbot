"""vxbot 的 pydantic-ai capability 集合。

参照 pydantic-ai-harness 的风格：每个能力一个子目录（`_capability.py` + `__init__.py`），
以 `@dataclass` 子类化 `AbstractCapability`，通过标准钩子承接原 VxHarness 的编排语义。
VxHarness 已拆分废弃，本包是其等价、可组合的官方风格实现。
"""

from .progress import ProgressReporter
from .reply_guard import EMPTY_LIMIT, EMPTY_NUDGE, TRUNCATION_NUDGE, EmptyReplyExceeded, ReplyGuard
from .self_critique import SelfCritique
from .steer import SteerCapability
from .usage import UsageAccounting

__all__ = [
    "EMPTY_LIMIT",
    "EMPTY_NUDGE",
    "TRUNCATION_NUDGE",
    "EmptyReplyExceeded",
    "ProgressReporter",
    "ReplyGuard",
    "SelfCritique",
    "SteerCapability",
    "UsageAccounting",
]
