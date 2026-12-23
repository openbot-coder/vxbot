"""RSI（self-improvement）内核：领域无关的自改进能力。

四条元纪律（全场景生效，任何领域插件无权关闭）：

1. 产出必过门 —— ``checklist.run_l0`` 程序化硬判 + 可选独立裁判（L1）
2. 失败必反思 —— ``reflexion`` 事件 → 归因 → 质检 → lessons 写入
3. 改动必人审 —— 一切写回走 preview-gate（--write + 人工复核）
4. 红线不可碰 —— ``policy.PolicyRegistry`` 只增不减，自动机制对红线只读

领域知识全部下沉到 ``vxbot.rsi.domains`` 五参数插件包；本包代码不含任何业务词汇。
"""

from vxbot.rsi.checklist import CheckResult, load_domain_checklist, run_l0
from vxbot.rsi.policy import PolicyRegistry, PolicyViolation
from vxbot.rsi.reflexion import (
    ReflexionEvent,
    append_lesson,
    build_reflection_prompt,
    validate_reflection,
)

__all__ = [
    "CheckResult",
    "load_domain_checklist",
    "run_l0",
    "PolicyRegistry",
    "PolicyViolation",
    "ReflexionEvent",
    "append_lesson",
    "build_reflection_prompt",
    "validate_reflection",
]
