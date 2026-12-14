"""插件实现验收：TaskRunnerPlugin(core) 委托、OutboundDispatcher 路由、WeComPlugin 包装。"""

from __future__ import annotations

import asyncio
import types

from vxbot.agent.plugins import OutboundDispatcher, TaskRunnerPlugin
from vxbot.bus import EventBus


def make_cfg():
    return types.SimpleNamespace(
        api_key="sk-test",
        base_url=None,
        model="fast",
        provider_name="openai",
        temperature=0,
        max_steps=3,
        bash_timeout=10,
        output_limit=8000,
        workdir=".",
        state_dir=".",
        agent_shell="auto",
        wecom_max_concurrency=2,
        wecom_task_timeout=0,
        compaction_fraction=0.85,
        context_window=128000,
        max_import_rounds=100,
        min_keep_rounds=50,
        wiki_stale_days=90,
        wiki_min_trust="unverified",
        web_proxy="",
        web_timeout=30,
        web_search_engine="bing",
        web_max_bytes=1000,
        web_max_chars=1000,
        web_allow_local=False,
        subagent_max_steps=10,
    )


def test_task_runner_plugin_is_core_and_delegates():
    bus = EventBus()
    plugin = TaskRunnerPlugin(bus, make_cfg())
    assert plugin.core and plugin.name == "task_runner"
    assert plugin.runner is not None
    assert plugin.topics == ()


def test_outbound_dispatcher_routes_by_target(tmp_path):
    async def scenario():
        bus = EventBus()
        dispatcher = OutboundDispatcher(bus)
        bus.register(dispatcher)
        sent = []
        dispatcher.register_channel("wecom:chat1", lambda text: sent.append(text))

        from vxbot.bus import EventEnvelope

        await bus.publish(EventEnvelope(topic="outbound", payload="hello", target="wecom:chat1"))
        await bus.drain()
        assert sent == ["hello"]

        # 未知 target 静默忽略
        await bus.publish(EventEnvelope(topic="outbound", payload="x", target="nope"))
        await bus.drain()
        assert sent == ["hello"]

    asyncio.run(scenario())


def test_outbound_dispatcher_async_sender():
    async def scenario():
        bus = EventBus()
        dispatcher = OutboundDispatcher(bus)
        bus.register(dispatcher)
        sent = []

        async def sender(text):
            sent.append(text)

        dispatcher.register_channel("telegram:u1", sender)
        from vxbot.bus import EventEnvelope

        await bus.publish(EventEnvelope(topic="outbound", payload={"text": "hi"}, target="telegram:u1"))
        await bus.drain()
        assert sent == ["hi"]

    asyncio.run(scenario())
