"""自评门 L1/L2 阻塞调用移出事件循环验收（issue #27 / 纪要 #37）：

- judge/refine 经 asyncio.to_thread + 进程级 Semaphore 执行：同步 HTTP 期间
  其它会话/协程正常推进，事件循环不再被最长 60s 的同步请求冻结
- 总超时（JUDGE_CALL_TIMEOUT）到点按「不静默通过」打回；refine 超时走原
  打回/降级路径——超时/非法响应/无 key 的降级语义不变
- judge() 同步接口保留（make_judge_fn 层不变，供其它调用方与单测复用）
"""

from __future__ import annotations

import asyncio
import time

import pytest
from pydantic_ai.exceptions import ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart

import vxbot.capabilities.self_critique._capability as cap_mod
from vxbot.capabilities.self_critique._capability import DEGRADE_PREFIX, SelfCritique


def _resp(text: str) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content=text)])


async def _gate(cap: SelfCritique, text: str) -> ModelResponse:
    return await cap.after_model_request(None, request_context=None, response=_resp(text))


def _slow_judge(seconds: float, ok: bool, why: str = ""):
    def judge(_text: str, _plugin: object) -> tuple[bool, str]:
        time.sleep(seconds)  # 模拟同步 HTTP（requests.post timeout）阻塞
        return ok, why

    return judge


def test_judge_blocking_does_not_freeze_loop():
    """验收 1：judge 同步阻塞 0.5s 期间，另一协程能在 0.1s 内持续推进。"""

    async def scenario() -> int:
        ticks = 0

        async def ticker() -> None:
            nonlocal ticks
            for _ in range(10):
                await asyncio.sleep(0.02)  # 10 次 × 0.02s = 0.2s ≪ judge 的 0.5s
                ticks += 1

        cap = SelfCritique(domain="", judge_fn=_slow_judge(0.5, ok=False, why="慢"))
        tick_task = asyncio.create_task(ticker())
        gate_task = asyncio.create_task(_gate(cap, "产出"))
        try:
            await gate_task  # judge 打回 → ModelRetry（预期）
        except ModelRetry:
            pass
        await tick_task
        return ticks

    ticks = asyncio.run(scenario())
    assert ticks >= 8, f"事件循环被同步 judge 冻结：0.5s 内仅推进 {ticks} 次"


def test_judge_timeout_rejected_not_silent():
    """验收 2（超时）：judge 超时按打回处理，绝不静默通过。"""
    monkey = pytest.MonkeyPatch()
    monkey.setattr(cap_mod, "JUDGE_CALL_TIMEOUT", 0.05)
    try:
        # judge 本会返回通过，但超时被拦截 → ModelRetry 打回
        cap = SelfCritique(domain="", judge_fn=_slow_judge(0.3, ok=True))
        with pytest.raises(ModelRetry, match="L1裁判超时"):
            asyncio.run(_gate(cap, "产出"))
        assert cap.stats["gated"] == 1
    finally:
        monkey.undo()


def test_refine_timeout_keeps_gate_path(monkeypatch: pytest.MonkeyPatch):
    """refine 超时按精修失败处理，走原有 ModelRetry/降级路径。"""
    monkeypatch.setattr(cap_mod, "JUDGE_CALL_TIMEOUT", 0.05)
    cap = SelfCritique(
        domain="",
        require_sources=True,  # L0 直接失败（无来源标注）→ 触发 refine
        refine_fn=lambda _t, _w: (time.sleep(0.3), "修稿 来源：官方")[1],
    )
    with pytest.raises(ModelRetry, match="自评门未通过"):
        asyncio.run(_gate(cap, "初稿"))
    # 精修未采纳，不产生降级标注
    assert cap.stats["degraded"] == 0


def test_judge_pass_threads_outcome_preserved():
    """判定语义不变：线程内 judge 通过 → 原样放行；失败 → 打回文案不变。"""
    ok_cap = SelfCritique(domain="", judge_fn=_slow_judge(0.01, ok=True))
    out = asyncio.run(_gate(ok_cap, "产出"))
    assert out.parts[0].content == "产出" and ok_cap.stats["gated"] == 0

    fail_cap = SelfCritique(domain="", judge_fn=_slow_judge(0.01, ok=False, why="证据不足"))
    with pytest.raises(ModelRetry, match="L1裁判打回: 证据不足"):
        asyncio.run(_gate(fail_cap, "产出"))


def test_concurrent_sessions_share_gate_without_deadlock():
    """进程级并发闸：多会话同时过门全部完成、结果互不串扰。"""
    caps = [SelfCritique(domain="", judge_fn=_slow_judge(0.05, ok=True)) for _ in range(4)]

    async def scenario() -> list[str]:
        outs = await asyncio.gather(*[_gate(c, f"产出{i}") for i, c in enumerate(caps)])
        return [o.parts[0].content for o in outs]

    assert asyncio.run(scenario()) == [f"产出{i}" for i in range(4)]


def test_refine_thread_success_still_applies_fix():
    """refine 经线程执行后行为不变：修稿过 L0 → 采纳替换。"""
    cap = SelfCritique(
        domain="",
        require_sources=True,
        refine_fn=lambda _t, _w: "修稿 来源：官方",
    )
    out = asyncio.run(_gate(cap, "初稿无标注"))
    assert out.parts[0].content == "修稿 来源：官方"
    assert cap.stats["gated"] == 1 and cap.stats["degraded"] == 0


def test_l1_retry_exhausted_degrade_prefix_unchanged():
    """重试耗尽 → 降级标注放行（前缀与数据不改动语义不变）。"""
    cap = SelfCritique(domain="", judge_fn=_slow_judge(0.01, ok=False, why="证据不足"))
    with pytest.raises(ModelRetry, match="自评门未通过"):
        asyncio.run(_gate(cap, "初稿"))  # 首次未过 → ModelRetry（streak=1）
    second = asyncio.run(_gate(cap, "初稿"))  # 重试耗尽（streak=2 > max_retry=1）→ 降级
    assert DEGRADE_PREFIX in second.parts[0].content
    assert cap.stats["degraded"] == 1
