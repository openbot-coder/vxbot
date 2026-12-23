"""L0 程序化质检：产出必过门的「代码判」层（不可协商）。

通用项（内核，恒定生效）：
- 超时：距触发总耗时不得超过预算
- 必填段：产出必须包含全部必填章节/数据段
- 来源标注：含数字的产出必须带来源标记（可选开启）

领域清单由插件 ``checklist.yaml`` 追加（``load_domain_checklist``），
未注册领域只跑通用项——降级运行，不阻塞。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

GENERIC_REQUIRED_SECTIONS: tuple[str, ...] = ()
"""通用必填段：空表示不设领域无关的必填章节（由插件补充）。"""

SOURCE_MARK_HINTS: tuple[str, ...] = ("来源", "source", "arXiv", "http")
"""来源标注的识别提示词（L0 只做存在性检测，不做语义判断）。"""


@dataclass(kw_only=True)
class CheckResult:
    """L0 判定结果。``failures`` 为空即放行；不放行则交付前必须降级标注。"""

    passed: bool
    failures: list[str] = field(default_factory=list)

    def __str__(self) -> str:  # pragma: no cover - 诊断用
        return "PASS" if self.passed else "FAIL: " + "; ".join(self.failures)


def run_l0(
    text: str,
    *,
    budget_seconds: float | None = None,
    elapsed_seconds: float | None = None,
    required_sections: tuple[str, ...] | list[str] | None = None,
    require_sources: bool = False,
    domain: str | None = None,
) -> CheckResult:
    """对产出文本执行 L0 硬检查。

    ``domain`` 非空时自动合并该领域插件清单；插件缺失按通用项降级。
    """
    failures: list[str] = []

    if budget_seconds is not None and elapsed_seconds is not None:
        if elapsed_seconds > budget_seconds:
            failures.append(
                f"超时：耗时 {elapsed_seconds:.0f}s 超过预算 {budget_seconds:.0f}s"
            )

    sections: list[str] = list(required_sections or GENERIC_REQUIRED_SECTIONS)
    if domain:
        sections.extend(load_domain_checklist(domain).get("required_sections", []))
    for sec in sections:
        if sec and sec not in text:
            failures.append(f"缺少必填段：{sec}")

    if require_sources and not any(h in text for h in SOURCE_MARK_HINTS):
        failures.append("缺少来源标注")

    return CheckResult(passed=not failures, failures=failures)


def load_domain_checklist(domain: str) -> dict[str, Any]:
    """读取领域插件的 ``checklist.yaml``；不存在返回空 dict（降级）。"""
    from vxbot.rsi.domains import domain_checklist_path

    path = domain_checklist_path(domain)
    if path is None or not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}
