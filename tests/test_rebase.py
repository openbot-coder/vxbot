"""逐响应落盘冲突 rebase 回归：run 进行中快照 revision 失配时以库内记录为基底重存。"""

import asyncio
import sqlite3

from pydantic_ai.models.function import FunctionModel
from test_vxbot import make_cfg, model_reply, tool_part

from vxbot.agent import core
from vxbot.agent.memory import session as session_mod
from vxbot.agent.memory.session import ConversationConflict


def test_interim_save_conflict_rebases_and_persists(tmp_path, monkeypatch):
    """第一次落盘成功建记录；第二次（同 run 后续响应节点）人为抛 ConversationConflict，
    rebase 分支以库内记录为基底重存——中间轮与最终结果都必须在库。"""
    calls = []
    real_save = session_mod.SQLiteConversationStore.save
    real_load = session_mod.SQLiteConversationStore.load
    state = {"n": 0}

    async def flaky_save(self, conversation, *, scope=None):
        state["n"] += 1
        if state["n"] == 2:
            raise ConversationConflict(conversation.conversation_id)
        if state["n"] == 4:
            raise sqlite3.OperationalError("database is locked")
        return await real_save(self, conversation, scope=scope)

    monkeypatch.setattr(session_mod.SQLiteConversationStore, "save", flaky_save)
    # rebase 后的重存也走 flaky_save：放行（n=3）
    monkeypatch.setattr(session_mod.SQLiteConversationStore, "load", real_load)

    def fn(messages, info):
        calls.append(len(messages))
        if len(calls) == 1:
            return model_reply(tool_calls=[tool_part("c1", "echo hi", "hi")])
        return model_reply("done")

    # n=4 的 OperationalError 只 warn 不中断（外层 except 覆盖）
    out = asyncio.run(core.run_agent("rebase任务", make_cfg(tmp_path), model=FunctionModel(function=fn)))
    assert out.startswith("done")

    db = sqlite3.connect(tmp_path / "sessions.db")
    texts = " ".join(t for (t,) in db.execute("select entry_text from entries"))
    assert "rebase任务" in texts
    assert "done" in texts
    assert "echo hi" in texts or "hi" in texts  # 中间工具轮已落盘


def test_interim_save_operational_error_only_warns(tmp_path, monkeypatch):
    """逐响应落盘撞上 OperationalError（如 db locked）：只 warn，不影响任务。"""
    real_save = session_mod.SQLiteConversationStore.save
    state = {"n": 0}

    async def flaky_save(self, conversation, *, scope=None):
        state["n"] += 1
        if state["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return await real_save(self, conversation, scope=scope)

    monkeypatch.setattr(session_mod.SQLiteConversationStore, "save", flaky_save)

    def fn(messages, info):
        return model_reply("完成")

    out = asyncio.run(core.run_agent("锁库任务", make_cfg(tmp_path), model=FunctionModel(function=fn)))
    assert out.startswith("完成")
