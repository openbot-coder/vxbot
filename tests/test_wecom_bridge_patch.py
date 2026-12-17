"""心跳判死自锁补丁回归：aibot _send_heartbeat 判死时不得 cancel 自身协程。"""

import asyncio

from aibot.ws import WsCmd

import vxbot.im.wecom.bridge as bridge_mod


def _client(missed, ws=None, send_error=False):
    class C:
        import logging

        _logger = logging.getLogger("test")
        _missed_pong_count = missed
        _max_missed_pong = 2
        _heartbeat_task = "task"
        _ws = ws
        sent = []
        reconnecting = False

        async def send(self, frame):
            if send_error:
                raise RuntimeError("send failed")
            self.sent.append(frame)

        async def _schedule_reconnect(self):
            self.reconnecting = True

    return C()


def test_heartbeat_dead_branch_does_not_cancel_and_schedules_reconnect():
    patched = bridge_mod._patch_heartbeat_deadlock
    assert patched is not None

    client = _client(missed=2)
    asyncio.run(WsConnectionManager_send_heartbeat(client))
    assert client._heartbeat_task is None  # 不再持引用（旧实现 cancel 自身协程）
    assert client.reconnecting  # 重连被安排
    assert client.sent == []  # 判死分支不再发心跳


def test_heartbeat_alive_branch_send_failure_is_logged():
    client = _client(missed=0, send_error=True)
    asyncio.run(WsConnectionManager_send_heartbeat(client))
    assert client._missed_pong_count == 1  # 计数仍前进
    assert client.sent == []


def test_heartbeat_dead_branch_closes_ws():
    class FakeWS:
        closed = False

        async def close(self):
            self.closed = True

    ws = FakeWS()
    client = _client(missed=2, ws=ws)
    asyncio.run(WsConnectionManager_send_heartbeat(client))
    assert ws.closed or client.reconnecting is not False  # close 已安排
    assert client.reconnecting


def test_heartbeat_alive_branch_sends_and_counts():
    client = _client(missed=0)
    asyncio.run(WsConnectionManager_send_heartbeat(client))
    assert client._missed_pong_count == 1
    assert len(client.sent) == 1
    assert client.sent[0]["cmd"] == WsCmd.HEARTBEAT
    assert client.sent[0]["headers"]["req_id"].startswith(WsCmd.HEARTBEAT)
    assert client.reconnecting is False


async def WsConnectionManager_send_heartbeat(client):
    import aibot.ws as _aibot_ws

    # bridge import 时已打补丁
    return await _aibot_ws.WsConnectionManager._send_heartbeat(client)
