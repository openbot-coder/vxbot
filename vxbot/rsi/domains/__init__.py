"""领域插件注册表（五参数模型，元纪律的「领域知识」装载处）。

一个领域插件 = 一个目录 ``vxbot/rsi/domains/<name>/``，五件套：

- ``tasks.md``          ① 任务类型（触发/输入/产出形态）
- ``checklist.yaml``    ② L0 质检清单（领域必填段等）
- ``policy.yaml``       ③ 硬策略红线（只增不减，装入 PolicyRegistry）
- ``metrics.yaml``      ④ 评估器指标（fitness 定义）
- ``reviewers.md``      ⑤ 审批人（哪类改动/产出需要人裁决）
- ``judge-prompt.md``   附加：L1 独立裁判 prompt

未注册领域 → ``generic_fallback()``：只跑内核通用项，降级不阻塞。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

DOMAINS_ROOT = Path(__file__).parent


@dataclass(kw_only=True)
class DomainPlugin:
    """五参数插件包。缺失的参数保持 None/空，内核按降级语义处理。"""

    name: str
    tasks: str = ""  # ① tasks.md 原文
    checklist: dict = field(default_factory=dict)  # ② checklist.yaml
    policy: dict = field(default_factory=dict)  # ③ policy.yaml
    metrics: dict = field(default_factory=dict)  # ④ metrics.yaml
    reviewers: str = ""  # ⑤ reviewers.md 原文
    judge_prompt: str = ""  # L1 裁判 prompt（空=该域只跑 L0）


def domain_dir(name: str) -> Path:
    return DOMAINS_ROOT / name


def domain_checklist_path(name: str) -> Path | None:
    """checklist.yaml 路径（供 checklist.load_domain_checklist 用）。"""
    if not name or not domain_dir(name).is_dir():
        return None
    return domain_dir(name) / "checklist.yaml"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _read_yaml(path: Path) -> dict:
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def load_domain(name: str) -> DomainPlugin | None:
    """装载五件套；目录不存在返回 None（调用方走 generic_fallback）。"""
    d = domain_dir(name)
    if not d.is_dir():
        return None
    return DomainPlugin(
        name=name,
        tasks=_read_text(d / "tasks.md"),
        checklist=_read_yaml(d / "checklist.yaml"),
        policy=_read_yaml(d / "policy.yaml"),
        metrics=_read_yaml(d / "metrics.yaml"),
        reviewers=_read_text(d / "reviewers.md"),
        judge_prompt=_read_text(d / "judge-prompt.md"),
    )


def generic_fallback() -> DomainPlugin:
    """未注册领域：纯内核通用项降级运行。"""
    return DomainPlugin(name="")


def load_all() -> dict[str, DomainPlugin]:
    """装载全部已注册插件（启动时装载一次）。"""
    out: dict[str, DomainPlugin] = {}
    for child in sorted(DOMAINS_ROOT.iterdir()):
        if child.is_dir() and not child.name.startswith(("_", "__")):
            plugin = load_domain(child.name)
            if plugin is not None:
                out[child.name] = plugin
    return out
