"""失败反思链（Reflexion 的工程化转译，元纪律 2：失败必反思）。

事件 → 独立归因（LLM 调用经 ``generate`` 回调注入，与被反思会话物理隔离）
→ 结构化质检（字段完整 / 带证据 / 非空泛复述）→ lessons.jsonl 追加
→ index 更新后由上下文管线自动注入下次任务。

成本纪律：每次失败反思最多 1 次 LLM 调用；质检不过重试 1 次，仍不过丢弃。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


def default_lessons_path() -> Path:
    """lessons.jsonl 默认路径：``RSI_LESSONS_PATH`` 环境变量优先，否则挂用户目录 ``~/.vxbot/memory/``。

    运行时解析（调用时求值），不在模块导入时锁死：既告别生产机硬编码
    /home/qbot，也避免 import 时 cwd 漂移导致路径漂移；父目录由写入方
    （append_lesson 的 mkdir）保证存在，读取方对缺失文件容错。
    """
    env = os.environ.get("RSI_LESSONS_PATH")
    if env:
        return Path(env)
    return Path.home() / ".vxbot" / "memory" / "rsi-lessons.jsonl"


REQUIRED_FIELDS = ("cause", "lesson", "trigger")
"""反思必须字段：归因、一句话教训、触发词。"""

EMPTY_PAT = ("不知道", "无法确定", "n/a", "无", "none")
"""空泛复述的判别词（命中即视为无效反思）。"""


@dataclass(kw_only=True)
class ReflexionEvent:
    """一次失败事件的最小描述。"""

    kind: str  # timeout / data_missing / user_rejected / error ...
    task: str  # 任务意图（一句话）
    summary: str  # 失败现场摘要
    evidence: str = ""  # worklog/日志引用（evidence id 或摘录）
    domain: str = ""  # 领域插件名（空=通用）

    def to_prompt_input(self) -> str:
        lines = [
            f"失败类型: {self.kind}",
            f"任务意图: {self.task}",
            f"失败现场: {self.summary}",
        ]
        if self.domain:
            lines.append(f"领域: {self.domain}")
        if self.evidence:
            lines.append(f"证据: {self.evidence}")
        return "\n".join(lines)


def build_reflection_prompt(event: ReflexionEvent) -> str:
    """构造归因 prompt。与被反思任务的 prompt 物理分离（独立会话执行）。"""
    return (
        "你是任务失败分析器。根据下面的失败事件做结构化归因，"
        "只输出 JSON（不要任何其他文字），字段：\n"
        '{"cause": "根本原因（一句话）", '
        '"lesson": "下次可执行的一句话教训", '
        '"trigger": "触发词（3-5个，用于按需召回）", '
        '"evidence": "支撑该归因的现场证据摘录"}\n'
        "要求：教训必须可执行、不得复述现象；证据不得为空。\n\n"
        "失败事件：\n" + event.to_prompt_input()
    )


def validate_reflection(data: Any) -> tuple[bool, str]:
    """反思质检（程序化）：字段齐全、非空泛、有证据。"""
    if not isinstance(data, dict):
        return False, "不是 JSON 对象"
    for key in REQUIRED_FIELDS:
        val = str(data.get(key, "")).strip()
        if not val:
            return False, f"缺少字段 {key}"
        if val.lower() in EMPTY_PAT:
            return False, f"字段 {key} 空泛复述：{val!r}"
    if not str(data.get("evidence", "")).strip():
        return False, "缺少证据 evidence"
    return True, ""


def parse_reflection(raw: str) -> dict[str, Any] | None:
    """从 LLM 输出提取 JSON（容忍围栏与前后缀杂讯）。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None


def append_lesson(path: Path, lesson: dict[str, Any], event: ReflexionEvent) -> None:
    """追加一条结构化教训到 lessons.jsonl（原子追加，带时间戳与事件溯源）。"""
    record = {
        "ts": time.time(),
        "kind": "lesson",
        "cause": lesson.get("cause", ""),
        "lesson": lesson.get("lesson", ""),
        "trigger": lesson.get("trigger", ""),
        "evidence": lesson.get("evidence") or event.evidence,
        "source_event": event.kind,
        "domain": event.domain,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def process_event(
    event: ReflexionEvent,
    generate: Callable[[str], str],
    lessons_path: Path,
    *,
    max_retry: int = 1,
) -> bool:
    """反思链主流程：生成 → 质检（重试 ≤1）→ 写入。返回是否入库成功。

    ``generate`` 为注入的 LLM 调用（独立会话/独立模型），保证与被反思任务隔离。
    """
    prompt = build_reflection_prompt(event)
    for attempt in range(1 + max_retry):
        raw = generate(prompt)
        parsed = parse_reflection(raw)
        if parsed is None:
            continue
        ok, _why = validate_reflection(parsed)
        if ok:
            append_lesson(lessons_path, parsed, event)
            return True
    return False
