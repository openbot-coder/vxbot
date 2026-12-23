"""L1 独立裁判（P1 接线，元纪律 1 的第二层）。

与被评产出**物理隔离**：独立 HTTP 请求（vxquant fast），不携带原会话任何历史——
「独立会话调 judge-prompt.md」的工程化落地。

判据来自域插件的 ``judge-prompt.md``（如 trade 域：score<80 即 fail）；
未提供 judge_prompt 的域 = 该域只跑 L0，直接通过（由 SelfCritique 的降级语义兜底）。

失败语义（绝不静默通过）：
- 裁判调用异常 / 输出不可解析 → (False, 原因)，由 SelfCritique 打回重做；
  重试耗尽后按其内置策略降级标注放行（带警告、不改数据）。
- ``VXQUANT_API_KEY`` 缺失 → ``make_judge_fn`` 返回 None：L1 未接线，
  SelfCritique 按「judge_fn 未注入」语义跳过该层（只跑 L0），不阻塞启动。
"""

from __future__ import annotations

import json
import os
from typing import Callable

LLM_API = "https://api.vxquant.com/v1/chat/completions"
LLM_MODEL = "fast"
MAX_PROMPT_TEXT = 6000  # 评审判词只看产出前段，防超长产出撑爆裁判上下文
PASS_SCORE = 80  # 与 trade/judge-prompt.md「score<80 即 fail」对齐

#: L1 裁判签名（与 SelfCritique.JudgeFn 一致）：(产出文本, 领域插件) -> (是否通过, 具体问题)
JudgeFn = Callable[[str, object], tuple[bool, str]]


def _parse_score_payload(raw: str) -> dict | None:
    """从裁判输出提取 JSON（容忍围栏与前后缀杂讯）。"""
    text = raw.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _default_caller(
    prompt: str, api_key: str
) -> str:  # pragma: no cover - 真实 HTTP 裁判调用，由注入 caller 的单元测试覆盖
    import requests

    resp = requests.post(
        LLM_API,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json={
            "model": LLM_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.0,
            "max_tokens": 1200,
        },
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"].get("content") or ""


def make_judge_fn(caller: Callable[[str, str], str] | None = None):
    """构造 L1 裁判。返回 ``(judge_fn | None, 不可用原因)``。

    ``caller``: ``(prompt, api_key) -> 裁判原始输出``，测试可注入假实现。
    """
    api_key = os.environ.get("VXQUANT_API_KEY", "")
    if not api_key:
        return None, "VXQUANT_API_KEY 未设置（L1 未接线，仅跑 L0）"
    call = caller or _default_caller

    def judge(text: str, plugin: object) -> tuple[bool, str]:
        judge_prompt = getattr(plugin, "judge_prompt", "") or ""
        if not judge_prompt.strip():
            return True, ""  # 该域无裁判清单 → L0-only
        prompt = f"{judge_prompt}\n\n待评产出：\n{text[:MAX_PROMPT_TEXT]}"
        try:
            raw = call(prompt, api_key)
        except Exception as exc:  # 绝不静默通过：调用失败按打回处理
            return False, f"L1裁判调用失败({type(exc).__name__}): {exc}"
        data = _parse_score_payload(raw)
        if data is None:
            return False, "L1裁判输出无法解析（不静默通过）"
        score = data.get("score")
        failures = data.get("failures") or []
        if not isinstance(score, (int, float)):
            return False, "L1裁判输出缺少数值 score（不静默通过）"
        if score < PASS_SCORE:
            why = "；".join(str(f) for f in failures if str(f).strip())
            return False, why or f"score={score} < {PASS_SCORE}"
        return True, ""

    return judge, ""
