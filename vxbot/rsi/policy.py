"""Policy 注册表：领域红线的通用执行机制（元纪律 4：红线不可碰）。

内核只提供机制，不定义内容——各领域在 ``policy.yaml`` 登记自己的红线产物
（文件路径、配置键、流程名），自动修改类机制（反思/自评/进化/元搜索）
在动任何东西前必须 ``assert_modifiable``。

元规则（属于内核，任何领域无权关闭）：
- 红线清单 **只增不减**：``unregister`` 一律拒绝
- 红线对自动机制 **只读**：命中红线抛 ``PolicyViolation``
"""

from __future__ import annotations

from pathlib import Path

import yaml


class PolicyViolation(RuntimeError):
    """试图让自动机制修改领域红线产物。"""


class PolicyRegistry:
    """单进程红线注册表。启动时由插件装载，运行期只读增长。"""

    def __init__(self) -> None:
        self._protected: dict[str, set[str]] = {}

    def register(self, domain: str, entries: list[str] | tuple[str, ...]) -> None:
        """登记领域红线（只增）。"""
        if not domain:
            raise ValueError("domain 不能为空")
        self._protected.setdefault(domain, set()).update(str(e) for e in entries)

    def load_plugin(self, domain: str, policy_path: Path) -> int:
        """从插件 ``policy.yaml`` 装载红线，返回新增条目数。"""
        if not policy_path.is_file():
            return 0
        data = yaml.safe_load(policy_path.read_text(encoding="utf-8")) or {}
        entries = data.get("protected", []) if isinstance(data, dict) else []
        before = len(self._protected.get(domain, ()))
        self.register(domain, entries)
        return len(self._protected.get(domain, ())) - before

    def unregister(self, domain: str, entry: str) -> None:  # noqa: ARG002
        """红线只增不减——移除操作永久拒绝。"""
        raise PolicyViolation(
            "红线只增不减：PolicyRegistry 不允许移除已登记的保护条目"
        )

    def is_protected(self, domain: str, target: str) -> bool:
        """判断目标（路径/键/流程名）是否命中该领域红线。"""
        for entry in self._protected.get(domain, ()):
            if target == entry or target.startswith(entry.rstrip("/") + "/"):
                return True
        return False

    def assert_modifiable(self, domain: str, target: str) -> None:
        """自动机制改东西前的强制检查；命中红线抛 ``PolicyViolation``。"""
        if self.is_protected(domain, target):
            raise PolicyViolation(
                f"红线保护：{domain} 域的 {target!r} 不允许被自动机制修改，"
                "只能走领域审批链"
            )

    def snapshot(self) -> dict[str, list[str]]:
        return {d: sorted(v) for d, v in self._protected.items()}


#: 进程级默认注册表（插件装载与自动机制共用同一实例）
registry = PolicyRegistry()
