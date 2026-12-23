"""RSI 自评门 capability（产出必过门）。默认不挂载，挂载方式见 docs/rsi-implementation-plan.md。"""

from vxbot.capabilities.self_critique._capability import DEGRADE_PREFIX, SelfCritique

__all__ = ["SelfCritique", "DEGRADE_PREFIX"]
