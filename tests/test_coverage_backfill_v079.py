"""v0.7.9 遗留模块覆盖率补齐：上下文预算/切块/压缩管线及 pai 教训注入等。"""

from __future__ import annotations

import asyncio
import dataclasses
import types
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import (
    CompactionPart,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from vxbot.agent.context import blocks as ctx_blocks
from vxbot.agent.context import budget, compact, pipeline, stats, transforms, triggers


def req(text: str) -> ModelRequest:
    return ModelRequest(parts=[UserPromptPart(content=text)])


def rep(text: str) -> ModelResponse:
    return ModelResponse(parts=[TextPart(content=text)])


def idx(text: str = "[memory-index] test") -> ModelRequest:
    return req(text)


def call(args: Any, tid: str = "c1", name: str = "read_file") -> ModelRequest:
    return ModelRequest(parts=[ToolCallPart(tool_name=name, args=args, tool_call_id=tid)])


def ret(content: Any, tid: str = "c1", name: str = "read_file") -> ModelResponse:
    return ModelResponse(parts=[ToolReturnPart(tool_name=name, content=content, tool_call_id=tid)])


class TestBudgetAndTriggers:
    def test_text_of_non_str_content(self):
        odd = types.SimpleNamespace(content=123, args={"k": 1})
        assert "123" in budget.text_of([ModelRequest(parts=[odd])])  # type: ignore[arg-type]

    def test_estimate_tokens_empty(self):
        assert budget.estimate_tokens([]) == 0

    def test_visible_messages_and_limits(self):
        msgs = [req("hello"), rep("world")]
        assert budget.visible_messages(msgs) == msgs
        assert budget.compact_budget(10_000) >= 1_000
        assert budget.trigger_threshold(10_000) >= 1

    def test_should_compact_real_usage(self):
        assert triggers.should_compact(messages=[], window=10_000, context_window_used=0.95)[0]
        assert triggers.should_compact(messages=[req("x" * 4000)], window=10, context_window_used=None)[0]
        assert triggers.should_compact(messages=[req("hi")], window=100_000, context_window_used=None) == (False, "")


class TestStatsAndBlocks:
    def test_record_stat_ignores_os_error(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(Path, "write_text", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk")))
        stats.record_stat(tmp_path, "k")

    def test_split_blocks_merges_index_only_head(self):
        msgs = [idx(), req("u1"), rep("a1"), req("u2")]
        assert len(ctx_blocks.split_blocks(msgs)) == 3


class TestPipeline:
    def test_split_rounds_merges_index_only_head(self):
        assert len(pipeline.split_rounds([idx(), req("u1"), rep("a1")])) == 1

    def test_truncate_by_rounds_and_index_injector(self, tmp_path: Path):
        msgs = [req("task"), rep("a1"), req("u1"), rep("a2"), req("u2"), rep("a3")]
        truncated = pipeline.truncate_by_rounds(msgs, max_rounds=1, min_rounds=1)
        assert any(
            "已按轮次截断" in str(p.content) for m in truncated for p in m.parts if isinstance(p, UserPromptPart)
        )

        assert pipeline.make_index_injector(None)(msgs) is msgs
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        (bundle / "index.md").write_text("- [[x]] — x\n", encoding="utf-8")
        injected = pipeline.make_index_injector(bundle)(msgs)
        assert transforms.is_index_injection(injected[0])
        assert pipeline.make_index_injector(bundle)(injected) is injected

        (bundle / "index.md").write_text("   \n", encoding="utf-8")
        assert pipeline.make_index_injector(bundle)(msgs) is msgs
        (bundle / "index.md").write_text("- [[x]] — x\n", encoding="utf-8")

        processed = pipeline.make_context_processor(bundle, 20, 1)(msgs)
        assert transforms.is_index_injection(processed[0])


class TestTransforms:
    def test_rebuild_fallback_on_type_error(self, monkeypatch: pytest.MonkeyPatch):
        msg = req("hello")
        monkeypatch.setattr(
            dataclasses,
            "replace",
            lambda *_a, **_kw: (_ for _ in ()).throw(TypeError("not a dataclass")),
        )
        out = transforms.rebuild(msg, [UserPromptPart(content="new")])
        assert str(out.parts[0].content) == "new"

    def test_deduplicate_file_reads_args_variants(self):
        msgs = [
            call('{"path": "a.py"}', "c1"),
            ret("first", "c1"),
            call("{bad", "c2"),
            ret("second", "c2"),
            call(["not", "dict"], "c3"),
            ret("third", "c3"),
            call({"path": "a.py"}, "c4"),
            ret("latest", "c4"),
        ]
        out = transforms.deduplicate_file_reads(msgs)
        assert len(out) == len(msgs)

    def test_clamp_oversized_and_prepare(self):
        msgs = [ret("x" * 500, "c1"), call({"k": "y" * 500}, "c1")]
        out = transforms.clamp_oversized(msgs, max_chars=100)
        assert len(out) == 2
        assert transforms.prepare_for_compact(msgs)


class TestCompact:
    def test_shrink_in_place_path(self):
        msgs = [req("x" * 9000), rep("y" * 9000)]
        out, part = compact.compact_messages(msgs, limit=10)
        assert part is not None and out

    def test_shrink_empty(self):
        assert compact._shrink_in_place([]) == ([], None)

    def test_head_oversized_and_tail_oversized(self):
        head = [req("H" * 40_100)]
        mid = [req("m" * 200), rep("n" * 200), req("m2" * 200), rep("n2" * 200)]
        tail = [req("T" * 60_100), rep("t" * 100)]
        out, part = compact.compact_messages([*head, *mid, *tail], limit=100)
        assert part is not None and out

        tail2 = [req("u"), call({"path": "x"}, "c9"), ret("Z" * 60_100, "c9"), rep("r")]
        out2, part2 = compact.compact_messages([*head, *mid, *tail2], limit=100)
        assert part2 is not None and out2

    def test_last_part_index_with_existing_compaction(self, monkeypatch: pytest.MonkeyPatch):
        head = [req("H")]
        mid1 = [req("m1" * 100), rep("r1" * 100)]
        mid2 = [req("m2" * 100), rep("r2" * 100)]
        tail = [rep("a"), ModelRequest(parts=[CompactionPart(content="旧摘要")])]
        monkeypatch.setattr(compact, "split_blocks", lambda _m: [head, mid1, mid2, tail])
        monkeypatch.setattr(
            compact,
            "estimate_tokens",
            lambda ms: sum(len(str(p.content)) for m in ms for p in getattr(m, "parts", [])),
        )
        out, part = compact.compact_messages([*head, *mid1, *mid2, *tail], limit=100)
        assert part is not None and any(isinstance(p, CompactionPart) for m in out for p in m.parts)

    def test_make_compaction_result(self, monkeypatch: pytest.MonkeyPatch):
        assert compact.make_compaction_result([req("hi")], limit=1000) is None
        msgs = [req("x" * 9000), rep("y" * 9000)]
        res = compact.make_compaction_result(msgs, limit=10, given=msgs)
        assert res is not None and res.part is not None

        part = CompactionPart(content="摘要")
        compacted = [req("a"), ModelRequest(parts=[part])]
        monkeypatch.setattr(compact, "compact_messages", lambda *_a, **_kw: (compacted, part))
        res2 = compact.make_compaction_result(msgs, limit=10, given=compacted)
        assert res2 is not None and res2.kept_from == len(compacted)

    def test_summarize_omitted(self):
        assert asyncio.run(compact.summarize_omitted(None, [])) is None

        class FakeAgent:
            async def run(self, prompt: str):
                return types.SimpleNamespace(output="事实摘要")

        assert asyncio.run(compact.summarize_omitted(FakeAgent(), [req("x")])) == "事实摘要"

        class FailingAgent:
            async def run(self, prompt: str):
                raise RuntimeError("boom")

        assert asyncio.run(compact.summarize_omitted(FailingAgent(), [req("x")])) is None
