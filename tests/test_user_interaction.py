"""用户交互回路验收：提问/回答配对（QuestionBoard）、企微出站媒体上传与桥层接线。

覆盖：agent.interact（参数校验/钳制）、im.base（问答配对）、im.wecom.outbound
（三步分片上传 + WeComChannel）、im.wecom.bridge（主动发送/上传入口/回答拦截）、
agent.runner（im_factory 注入）与 agent.core（im 透传进 deps）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from contextlib import suppress
from types import SimpleNamespace

import pytest

from vxbot.agent.core import run_agent
from vxbot.agent.runner import TaskRunner
from vxbot.agent.tools import interact
from vxbot.bus import TOPIC_IM_MESSAGE, MessageBus
from vxbot.im.base import InboundMessage, MediaRef, QuestionBoard, format_answer
from vxbot.im.wecom import outbound as outbound_mod
from vxbot.im.wecom.bridge import WeComBridge
from vxbot.im.wecom.outbound import (
    CMD_UPLOAD_CHUNK,
    CMD_UPLOAD_FINISH,
    CMD_UPLOAD_INIT,
    WeComChannel,
    format_question,
    upload_media,
)

_REAL_SLEEP = asyncio.sleep


async def _fast_sleep(delay, *args, **kwargs):
    return await _REAL_SLEEP(0)


def make_cfg(state_dir, **overrides):
    values = {
        "api_key": "sk-test",
        "base_url": None,
        "model": "fast",
        "temperature": 0,
        "max_steps": 5,
        "bash_timeout": 60,
        "output_limit": 8000,
        "workdir": str(state_dir),
        "state_dir": state_dir,
        "wecom_bot_id": "",
        "wecom_secret": "",
        "wecom_ws_url": "wss://example.invalid",
        "wecom_heartbeat": 30,
        "wecom_reconnect_delay": 5,
        "wecom_max_concurrency": 2,
        "wecom_bot_name": "vxbot",
        "wecom_allow_from": "*",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ---------------------------------------------------------------- format_answer / format_question


def test_format_answer_with_and_without_text():
    assert format_answer("  42  ") == "42"
    assert format_answer("") == "（无文字内容）"
    refs = [
        MediaRef(kind="image", path="/tmp/a.png", filename="a.png"),
        MediaRef(kind="file", path="/tmp/b.txt", filename="b.txt"),
    ]
    assert format_answer("看图", refs) == "看图\n[图片] a.png\n[文件] b.txt"


def test_format_question_with_and_without_options():
    assert format_question("目标是什么？", None) == "目标是什么？"
    assert format_question("目标是什么？", []) == "目标是什么？"
    text = format_question("目标是什么？", ["性能", "可读性"])
    assert "1. 性能" in text and "2. 可读性" in text and "序号" in text


# ---------------------------------------------------------------- QuestionBoard


def test_question_board_offer_and_close():
    async def scenario():
        board = QuestionBoard()
        future = board.open("single:u", "u")
        assert board.offer("other:u", "u", "x") is False  # 不同会话不消费
        assert board.offer("single:u", "other", "x") is False  # 不同用户不消费
        assert board.offer("single:u", "u", "42") is True
        assert future.result() == "42"
        assert board.offer("single:u", "u", "迟到") is False  # 已消费，不再命中
        board.close("single:u", "u")  # 无等待提问时是空操作
        assert board.offer("single:u", "u", "x") is False

    asyncio.run(scenario())


def test_question_board_close_cancels_and_ignores_mismatch():
    async def scenario():
        board = QuestionBoard()
        first = board.open("single:u", "u")
        board.close("single:u", "u", first)
        assert first.cancelled()

        second = board.open("single:u", "u")
        board.close("single:u", "u", first)  # future 不匹配：不误删新提问
        assert not second.done()
        board.close("single:u", "u", second)
        assert second.cancelled()
        assert board.offer("single:u", "u", "x") is False

    asyncio.run(scenario())


def test_question_board_open_replaces_pending():
    async def scenario():
        board = QuestionBoard()
        old = board.open("single:u", "u")
        new = board.open("single:u", "u")
        assert old.result() == "（该提问已被新的提问取代）"
        assert board.offer("single:u", "u", "A") is True
        assert new.result() == "A"

    asyncio.run(scenario())


# ---------------------------------------------------------------- interact（Agent 侧工具公共层）


class RecordingChannel:
    """记录 ask/send_file 调用的假通道；answer 由 ask 返回。"""

    def __init__(self, answer: str = "答案", fail_send: bool = False):
        self.answer = answer
        self.fail_send = fail_send
        self.asked: list[tuple[str, list[str] | None, float]] = []
        self.sent: list[tuple[bytes, str, str]] = []

    async def ask(self, question, options=None, timeout=300.0):
        self.asked.append((question, options, timeout))
        return self.answer

    async def send_file(self, data, filename, kind="file"):
        self.sent.append((data, filename, kind))
        if self.fail_send:
            return "错误：文件消息发送失败（长连接不可用）"
        return f"已发送 {filename}（{len(data)} 字节）"


def test_ask_channel_clamps_and_cleans():
    channel = RecordingChannel()

    assert asyncio.run(interact.ask(channel, "  选哪个？  ", [" A ", "", " B "], 1.0)) == "答案"
    assert channel.asked[-1] == ("选哪个？", ["A", "B"], interact.ASK_TIMEOUT_MIN)

    asyncio.run(interact.ask(channel, "q", None, 99999))
    assert channel.asked[-1] == ("q", [], interact.ASK_TIMEOUT_MAX)

    asyncio.run(interact.ask(channel, "q", None, "bad"))
    assert channel.asked[-1] == ("q", [], interact.ASK_TIMEOUT_DEFAULT)

    asyncio.run(interact.ask(channel, "q", None, None))
    assert channel.asked[-1] == ("q", [], interact.ASK_TIMEOUT_DEFAULT)


def test_ask_channel_validation_errors():
    assert asyncio.run(interact.ask(None, "q")) == interact.NO_CHANNEL
    assert "question 不能为空" in asyncio.run(interact.ask(RecordingChannel(), "   "))
    assert "question 不能为空" in asyncio.run(interact.ask(RecordingChannel(), None))


def test_send_file_channel_errors_and_happy(tmp_path, monkeypatch):
    channel = RecordingChannel()
    assert asyncio.run(interact.send_file(None, "a.txt", tmp_path)) == interact.NO_CHANNEL

    # 缺失文件
    assert "文件不存在" in asyncio.run(interact.send_file(channel, "missing.txt", tmp_path))

    # 超限：先于读盘拒绝
    (tmp_path / "big.bin").write_bytes(b"12345")
    monkeypatch.setattr(interact, "MAX_SEND_BYTES", 4)
    assert "20MB 上限" in asyncio.run(interact.send_file(channel, "big.bin", tmp_path))
    assert not channel.sent, "超限文件不应读盘发送"
    monkeypatch.undo()

    # 正常发送：图片后缀自动按 image，filename 清洗掉目录成分
    (tmp_path / "plot.png").write_bytes(b"PNGDATA")
    out = asyncio.run(interact.send_file(channel, "plot.png", tmp_path))
    assert out == "已发送 plot.png（7 字节）"
    assert channel.sent == [(b"PNGDATA", "plot.png", "image")]

    # 显式 kind 与自定义 filename
    out = asyncio.run(interact.send_file(channel, "plot.png", tmp_path, kind="file", filename="../x.png"))
    assert out == "已发送 x.png（7 字节）"
    assert channel.sent[-1] == (b"PNGDATA", "x.png", "file")


def test_media_kind_and_clean_filename(tmp_path):
    png = tmp_path / "a.PNG"
    txt = tmp_path / "a.txt"
    assert interact.media_kind(png, "auto") == "image"
    assert interact.media_kind(txt, "auto") == "file"
    assert interact.media_kind(png, "file") == "file"
    assert interact.media_kind(png, "image") == "image"
    assert interact.media_kind(png, "weird") == "image"  # 非法 kind 走后缀判断
    assert interact.clean_filename("..\\dir\\a.txt", "f") == "a.txt"
    assert interact.clean_filename("../..", "f") == "f"
    assert interact.clean_filename("", "f") == "f"
    assert interact.clean_filename(".", "f") == "f"
    assert interact.clean_filename("..", "f") == "f"


# ---------------------------------------------------------------- outbound.upload_media（三步分片上传）


def make_upload_stub(frames_by_cmd):
    """按 cmd 返回响应帧的 send_reply 桩；记录 (req_id, body, cmd)。"""
    calls: list[tuple[str, dict, str]] = []

    async def send_reply(req_id, body, cmd):
        calls.append((req_id, body, cmd))
        frame = frames_by_cmd[cmd]
        return frame() if callable(frame) else frame

    return send_reply, calls


def test_upload_media_single_chunk():
    data = b"hello-wechat"
    send_reply, calls = make_upload_stub(
        {
            CMD_UPLOAD_INIT: {"body": {"upload_id": "u1"}},
            CMD_UPLOAD_CHUNK: {"body": {}},
            CMD_UPLOAD_FINISH: {"body": {"media_id": "m1", "type": "file", "created_at": "t"}},
        }
    )

    media_id = asyncio.run(upload_media(send_reply, data, type="file", filename="a.txt"))

    assert media_id == "m1"
    assert [c[2] for c in calls] == [CMD_UPLOAD_INIT, CMD_UPLOAD_CHUNK, CMD_UPLOAD_FINISH]
    init = calls[0][1]
    assert init["type"] == "file" and init["filename"] == "a.txt"
    assert init["total_size"] == len(data) and init["total_chunks"] == 1
    assert init["md5"] == hashlib.md5(data).hexdigest()
    chunk = calls[1][1]
    assert chunk["upload_id"] == "u1" and chunk["chunk_index"] == 0
    assert base64.b64decode(chunk["base64_data"]) == data
    assert calls[2][1] == {"upload_id": "u1"}


def test_upload_media_multi_chunk(monkeypatch):
    monkeypatch.setattr(outbound_mod, "UPLOAD_CHUNK_SIZE", 4)
    data = b"abcdefghijkl"  # 3 片
    send_reply, calls = make_upload_stub(
        {
            CMD_UPLOAD_INIT: {"body": {"upload_id": "u9"}},
            CMD_UPLOAD_CHUNK: {"body": {}},
            CMD_UPLOAD_FINISH: {"body": {"media_id": "m9"}},
        }
    )

    assert asyncio.run(upload_media(send_reply, data, type="image", filename="p.png")) == "m9"
    chunks = [c[1] for c in calls if c[2] == CMD_UPLOAD_CHUNK]
    assert [c["chunk_index"] for c in chunks] == [0, 1, 2]
    assert [base64.b64decode(c["base64_data"]) for c in chunks] == [b"abcd", b"efgh", b"ijkl"]


def test_upload_media_too_many_chunks(monkeypatch):
    monkeypatch.setattr(outbound_mod, "UPLOAD_MAX_CHUNKS", 0)
    with pytest.raises(ValueError, match="超过上限"):
        asyncio.run(upload_media(None, b"x", type="file", filename="f"))


def test_upload_media_init_without_upload_id():
    send_reply, _ = make_upload_stub({CMD_UPLOAD_INIT: {"body": {}, "errcode": 1}})
    with pytest.raises(RuntimeError, match="上传初始化失败"):
        asyncio.run(upload_media(send_reply, b"x", type="file", filename="f"))


def test_upload_media_chunk_retry_then_success(monkeypatch):
    sleeps: list[float] = []

    async def record_sleep(delay, *args, **kwargs):
        sleeps.append(delay)

    monkeypatch.setattr(outbound_mod, "sleep", record_sleep)
    attempts = {"n": 0}

    async def flaky(req_id, body, cmd):
        if cmd == CMD_UPLOAD_CHUNK:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("网络抖动")
            return {"body": {}}
        if cmd == CMD_UPLOAD_INIT:
            return {"body": {"upload_id": "u1"}}
        return {"body": {"media_id": "m1"}}

    assert asyncio.run(upload_media(flaky, b"x", type="file", filename="f")) == "m1"
    assert sleeps == [0.5]


def test_upload_media_chunk_failure_exhausts_retries(monkeypatch):
    monkeypatch.setattr(outbound_mod, "sleep", _fast_sleep)

    async def always_fail(req_id, body, cmd):
        if cmd == CMD_UPLOAD_INIT:
            return {"body": {"upload_id": "u1"}}
        raise RuntimeError("持续失败")

    with pytest.raises(RuntimeError, match="分片 0 上传失败"):
        asyncio.run(upload_media(always_fail, b"x", type="file", filename="f"))


def test_upload_media_finish_without_media_id():
    send_reply, _ = make_upload_stub(
        {
            CMD_UPLOAD_INIT: {"body": {"upload_id": "u1"}},
            CMD_UPLOAD_CHUNK: {"body": {}},
            CMD_UPLOAD_FINISH: {"body": {}},
        }
    )
    with pytest.raises(RuntimeError, match="上传收尾失败"):
        asyncio.run(upload_media(send_reply, b"x", type="file", filename="f"))


# ---------------------------------------------------------------- WeComChannel（提问 / 发文件）


def make_channel(questions=None, answer_fn=None, send_ok=True, upload_fn=None):
    board = questions or QuestionBoard()
    sent: list[tuple[str, dict]] = []
    uploads: list[tuple[bytes, str, str]] = []

    async def fake_send(chatid, body):
        sent.append((chatid, body))
        if answer_fn is not None:
            answer_fn(board)
        return send_ok

    async def fake_upload(data, kind, filename):
        uploads.append((data, kind, filename))
        if isinstance(upload_fn, Exception):
            raise upload_fn
        return upload_fn or "m1"

    channel = WeComChannel(
        questions=board,
        send_message=fake_send,
        upload=fake_upload,
        chat="single:u",
        user="u",
        chatid="u",
    )
    return channel, board, sent, uploads


def test_channel_ask_happy_path():
    def answer(board):
        assert board.offer("single:u", "u", "42") is True

    channel, board, sent, _ = make_channel(answer_fn=answer)
    out = asyncio.run(channel.ask("目标？", ["A", "B"], 5.0))

    assert out == "42"
    assert sent[0][0] == "u"
    body = sent[0][1]
    assert body["msgtype"] == "markdown" and "1. A" in body["markdown"]["content"]
    assert board.offer("single:u", "u", "x") is False  # 已消费并关闭


def test_channel_ask_timeout_returns_sentinel():
    channel, board, _, _ = make_channel()
    out = asyncio.run(channel.ask("在吗？", None, 0.05))

    assert "等待用户回答超时" in out and "0 秒" in out
    assert board.offer("single:u", "u", "x") is False  # 超时后关闭，迟到消息落回正常调度


def test_channel_ask_send_failure():
    channel, board, _, _ = make_channel(send_ok=False)
    out = asyncio.run(channel.ask("在吗？"))

    assert "问题发送失败" in out
    assert board.offer("single:u", "u", "x") is False  # 发送失败也走 finally 关闭


def test_channel_ask_cancel_cleans_board():
    channel, board, _, _ = make_channel()

    async def scenario():
        task = asyncio.create_task(channel.ask("在吗？", None, 300))
        await _REAL_SLEEP(0)  # 让 ask 走到 open + send
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        assert board.offer("single:u", "u", "x") is False

    asyncio.run(scenario())


def test_channel_send_file_happy_and_kind():
    channel, _, sent, uploads = make_channel()

    out = asyncio.run(channel.send_file(b"PNG", "p.png", "image"))
    assert out == "已发送 p.png（3 字节）"
    assert uploads == [(b"PNG", "image", "p.png")]
    assert sent[0][1] == {"msgtype": "image", "image": {"media_id": "m1"}}

    asyncio.run(channel.send_file(b"TXT", "a.txt", "file"))
    assert sent[-1][1] == {"msgtype": "file", "file": {"media_id": "m1"}}

    asyncio.run(channel.send_file(b"TXT", "a.txt", "weird"))  # 非法 kind 归一为 file
    assert uploads[-1] == (b"TXT", "file", "a.txt")


def test_channel_send_file_errors(tmp_path, monkeypatch):
    channel, _, sent, _ = make_channel(upload_fn=RuntimeError("炸了"))

    assert "文件内容为空" in asyncio.run(channel.send_file(b"", "a.txt"))
    out = asyncio.run(channel.send_file(b"12345", "a.txt"))
    assert "素材上传失败" in out and "炸了" in out

    monkeypatch.setattr(outbound_mod, "MAX_FILE_BYTES", 4)
    assert "20MB 上限" in asyncio.run(channel.send_file(b"12345", "a.txt"))

    ok_channel, _, _, _ = make_channel(send_ok=False)
    out = asyncio.run(ok_channel.send_file(b"TXT", "a.txt"))
    assert "文件消息发送失败" in out


# ---------------------------------------------------------------- bridge（主动发送 / 上传入口 / 回答拦截）


class FakeSdk:
    """替代 WSClient：记录主动发送与上传帧，不建立连接。"""

    def __init__(self):
        self.messages: list[tuple[str, dict]] = []
        self.frames: list[tuple[str, dict, str]] = []
        self.reply_streams: list[tuple[str, str, bool]] = []
        self.raise_on_send = False
        sdk = self
        manager = SimpleNamespace()

        async def send_message(chatid, body):
            if sdk.raise_on_send:
                raise RuntimeError("断了")
            sdk.messages.append((chatid, body))
            return {"errcode": 0}

        async def send_reply(req_id, body, cmd):
            sdk.frames.append((req_id, body, cmd))
            if cmd == CMD_UPLOAD_INIT:
                return {"body": {"upload_id": "u1"}}
            if cmd == CMD_UPLOAD_FINISH:
                return {"body": {"media_id": "m7"}}
            return {"body": {}}

        async def reply_stream(frame, stream_id, content, finish=False, **kwargs):
            sdk.reply_streams.append((stream_id, content, finish))
            return {"errcode": 0}

        manager.send_reply = send_reply
        self._ws_manager = manager
        self.send_message = send_message
        self.reply_stream = reply_stream


def make_bridge(tmp_path, bus=None):
    bridge = WeComBridge(make_cfg(tmp_path), bus=bus)
    bridge.sdk = FakeSdk()
    return bridge


def test_bridge_channel_for_chatid_derivation(tmp_path):
    bridge = make_bridge(tmp_path)

    single = bridge.channel_for(SimpleNamespace(chat="single:u1", user="u1", chattype="single"))
    assert single.chatid == "u1" and single.user == "u1" and single.questions is bridge.questions

    group = bridge.channel_for(SimpleNamespace(chat="g1", user="u1", chattype="group"))
    assert group.chatid == "g1"

    default = bridge.channel_for(SimpleNamespace(chat="single:u1", user="u1"))
    assert default.chatid == "u1"  # 缺省按单聊


def test_bridge_send_proactive_and_upload(tmp_path):
    bridge = make_bridge(tmp_path)

    assert asyncio.run(bridge._send_proactive("u", {"msgtype": "markdown"})) is True
    assert bridge.sdk.messages == [("u", {"msgtype": "markdown"})]

    bridge.sdk.raise_on_send = True
    bridge.SEND_FAILURES_BEFORE_RECOVER = 99  # 本用例只验证失败返回，不触发重建

    async def scenario():
        assert await bridge._send_proactive("u", {"msgtype": "markdown"}) is False
        await asyncio.sleep(0)  # 让后台重建任务跑到阈值判断后退出

    asyncio.run(scenario())

    # 上传入口：帧走底层 send_reply，返回 media_id
    media_id = asyncio.run(bridge._upload_media(b"hi", "file", "a.txt"))
    assert media_id == "m7"
    assert [c[2] for c in bridge.sdk.frames] == [CMD_UPLOAD_INIT, CMD_UPLOAD_CHUNK, CMD_UPLOAD_FINISH]
    assert bridge.sdk.frames[0][1]["filename"] == "a.txt"


def test_bridge_consumes_answer_for_pending_question(tmp_path):
    bus = MessageBus()
    bridge = make_bridge(tmp_path, bus=bus)
    inbound: list = []
    bus.on(TOPIC_IM_MESSAGE, inbound.append)
    future_box = {}

    frame = {
        "headers": {"req_id": "r1"},
        "body": {
            "msgid": "m9",
            "chattype": "single",
            "msgtype": "text",
            "text": {"content": "42"},
            "from": {"userid": "u1"},
        },
    }

    async def scenario():
        future_box["f"] = bridge.questions.open("single:u1", "u1")
        await bridge._on_message(frame)
        await bus.drain()

    asyncio.run(scenario())
    future = future_box["f"]

    assert future.done() and future.result() == "42"
    assert inbound == [], "回答不应进入任务调度"
    assert bridge.sessions == {}
    assert any("已收到回答" in content for _, content, _ in bridge.sdk.reply_streams)


def test_runner_injects_im_channel(tmp_path, monkeypatch):
    from vxbot.agent import runner as runner_mod

    captured = {}

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        captured["im"] = im
        return "ok"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)
    marker = object()

    async def scenario():
        cfg = make_cfg(tmp_path)
        bus = MessageBus()
        TaskRunner(cfg, bus, im_factory=lambda msg: marker)
        bus.emit(
            TOPIC_IM_MESSAGE,
            InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"),
        )
        await bus.drain()

    asyncio.run(scenario())
    assert captured["im"] is marker


def test_runner_without_factory_passes_none(tmp_path, monkeypatch):
    from vxbot.agent import runner as runner_mod

    captured = {"im": "unset"}

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        captured["im"] = im
        return "ok"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        cfg = make_cfg(tmp_path)
        bus = MessageBus()
        TaskRunner(cfg, bus)
        bus.emit(
            TOPIC_IM_MESSAGE,
            InboundMessage(chat="c", user="u", text="t", task="t", msgid="m"),
        )
        await bus.drain()

    asyncio.run(scenario())
    assert captured["im"] is None


def test_runner_passes_chat_scope(tmp_path, monkeypatch):
    """run_agent 的 scope 应是 channel+chat：同会话追问续接同一份历史（短期记忆）。"""
    from vxbot.agent import runner as runner_mod

    captured = {"scopes": []}

    async def fake_agent(task, cfg, on_progress=None, attachments=None, steer=None, im=None, scope=None):
        captured["scopes"].append(scope)
        return "ok"

    monkeypatch.setattr(runner_mod, "run_agent", fake_agent)

    async def scenario():
        cfg = make_cfg(tmp_path, wecom_bot_id="wwTEST")
        bus = MessageBus()
        TaskRunner(cfg, bus)
        bus.emit(
            TOPIC_IM_MESSAGE,
            InboundMessage(chat="single:u1", user="u1", text="追问", task="t", msgid="m"),
        )
        bus.emit(
            TOPIC_IM_MESSAGE,
            InboundMessage(chat="wrGROUP123", user="u2", text="群里问", task="t2", msgid="m2", chattype="group"),
        )
        await bus.drain()

    asyncio.run(scenario())
    # 单聊 = channel+用户，群聊 = channel+chatid；两个会话各自独立
    assert set(captured["scopes"]) == {"wwTEST:single:u1", "wwTEST:wrGROUP123"}


def test_run_agent_threads_im_into_deps(tmp_path):
    """run_agent(im=...) 应把通道放进 AgentDeps 并被工具使用（经 ask_user_question 观测）。"""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from tests._stream_helper import streamable_model

    channel = RecordingChannel(answer="A")
    script = [
        ModelResponse(
            parts=[ToolCallPart(tool_name="ask_user_question", args={"question": "选哪个？"}, tool_call_id="c1")]
        ),
        ModelResponse(parts=[TextPart(content="完成")]),
    ]
    seen = []

    def scripted(messages, info):
        seen.append(1)
        return script[min(len(seen) - 1, len(script) - 1)]

    asyncio.run(run_agent("任务", make_cfg(tmp_path), model=streamable_model(scripted), im=channel))
    # ask_user_question 被调用即证明 run_agent 的 im 已透传进 AgentDeps 并被工具拿到
    assert channel.asked and channel.asked[0][0] == "选哪个？"
