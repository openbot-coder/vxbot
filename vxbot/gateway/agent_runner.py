"""Gateway P1 AgentRunner（issue #53）：三源归一、会话路由、LLM 并发委托与汇总。

全部走总线与出口白名单；能力调用强鉴权（决策 10，fail-closed）；
单一 transducer 取代入站/调度/编排三条直连路径，不引入声明式 DAG。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..bus import TOPIC_AGENT_PROGRESS, TOPIC_AGENT_RESULT, EventBus, EventEnvelope
from .channel_wecom import TOPIC_IM_MESSAGE
from .contract import GatewayEnvelope, GatewayPlugin
from .jobrunner import (
    TOPIC_GATEWAY_AUDIT,
    TOPIC_OUTBOUND_NOTIFY,
    TOPIC_SCHEDULE_FIRED,
    TOPIC_TASK_COMPLETED,
    TOPIC_TASK_ERROR,
)
from .session_ops import SessionOps

TOPIC_AGENT_REQUEST = "agent.request"

Runner = Callable[..., Awaitable[Any]]
Planner = Callable[[str], Awaitable[list[str]]]

logger = logging.getLogger(__name__)


@dataclass
class AgentTask:
    """归一化后的会话运行任务（三源共用）。"""

    source: str
    text: str
    scope: str
    target: str
    trace_id: str
    job_id: str = ""
    auth: dict[str, Any] = field(default_factory=dict)
    delegated: bool = False
    parent_trace_id: str = ""
    subtask_id: str = ""
    orchestrate: bool = False
    subtasks: list[str] = field(default_factory=list)
    steer_mode: bool = False
    user: str = ""
    chattype: str = "single"
    msgid: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)


async def _default_runner(
    text: str,
    cfg: Any,
    *,
    scope: str,
    im: Any = None,
    on_progress: Any = None,
    attachments: list[Any] | None = None,
) -> str:
    """默认执行器：复用 vxbot 既有 Agent 会话入口（带会话通道与进度回调）。"""
    from ..agent.core import run_agent

    return await run_agent(text, cfg, on_progress, attachments, im=im, scope=scope)


async def _default_planner(text: str, runner: Runner, cfg: Any, scope: str) -> list[str]:
    """LLM 自主编排：由模型输出并行子任务 JSON 数组，失败时退化为单任务。"""
    prompt = f"把下面任务拆成 2-4 个可并行的子任务，只输出 JSON 字符串数组，不要解释：\n{text}"
    try:
        raw = await runner(prompt, cfg, scope=scope)
    except Exception as exc:  # noqa: BLE001 - 规划失败不得阻断主任务
        logger.warning("gateway 编排规划失败：%s", exc)
        return [text]
    match = re.search(r"\[[\s\S]*\]", str(raw))
    if match:
        try:
            items = json.loads(match.group())
            if isinstance(items, list):
                subtasks = [str(x).strip() for x in items if str(x).strip()]
                if subtasks:
                    return subtasks[:4]
        except (ValueError, TypeError):
            pass
    return [text]


class AgentRunner(GatewayPlugin):
    """三源 → 会话 → task.completed/error；支持 LLM 并发委托+汇总。"""

    name = "gateway.agent_runner"
    role = "transducer"
    priority = 100  # 晚于 WeComChannel(10) 与 SessionOps(50)
    listen = (TOPIC_IM_MESSAGE, TOPIC_SCHEDULE_FIRED, TOPIC_AGENT_REQUEST)
    allowed_publish = (
        TOPIC_TASK_COMPLETED,
        TOPIC_TASK_ERROR,
        TOPIC_OUTBOUND_NOTIFY,
        TOPIC_GATEWAY_AUDIT,
    )

    def __init__(
        self,
        bus: EventBus,
        *,
        kernel: Any = None,
        runner: Runner | None = None,
        planner: Planner | None = None,
        session_ops: SessionOps | None = None,
        cfg: Any = None,
        notify: bool = True,
        runtime_token: str = "",
        delegate_timeout: float = 30.0,
        im_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        super().__init__(bus)
        self.kernel = kernel
        # im_factory(InboundMessage) → 会话出站通道（ask_user_question / send_user_file 用）；
        # 由 bootstrap 注入（生产为 WeComBridge.channel_for），未注入时 → 无通道降级
        self.im_factory = im_factory
        self.runner: Runner = runner or _default_runner
        self.planner: Planner | None = planner
        self.session_ops = session_ops
        self.cfg = cfg
        self.notify = notify
        self.runtime_token = runtime_token
        self.delegate_timeout = delegate_timeout
        self._delegations: dict[str, list[dict[str, Any]]] = {}
        self._orch_waits: dict[str, asyncio.Future] = {}
        self._orch_expected: dict[str, int] = {}
        # 同一会话（scope）串行：并发跑同一 scope 会交错写会话历史、抢同一个进度气泡。
        # 键=scope，量级=会话数（有界于实际聊天数），常驻不回收以免出现排队竞争。
        self._scope_locks: dict[str, asyncio.Lock] = {}

    def bind_kernel(self, kernel: Any) -> None:
        self.kernel = kernel

    def bind_session_ops(self, session_ops: SessionOps) -> None:
        self.session_ops = session_ops

    def bind_config(self, cfg: Any) -> None:
        self.cfg = cfg

    def bind_im_factory(self, im_factory: Any) -> None:
        """注入会话出站通道工厂（bootstrap 负责接线，config 里没法放 callable）。"""
        self.im_factory = im_factory

    # -- 契约入口 -----------------------------------------------------------
    async def handle(self, envelope: EventEnvelope) -> list[GatewayEnvelope]:  # noqa: A003
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        if envelope.source == self.name and not payload.get("delegated"):
            return [self._audit("recursion_denied", {"topic": envelope.topic, "trace_id": envelope.trace_id})]
        if payload.get("gateway_hop") == "loop":
            return [self._audit("recursion_denied", {"topic": envelope.topic, "trace_id": envelope.trace_id})]

        task = self._normalize(envelope, payload)
        if task is None:
            return [self._audit("event_ignored", {"topic": envelope.topic, "source": envelope.source})]

        denied = self._authorize(envelope, task)
        if denied is not None:
            return [denied]

        # 企微会话来源：同一 scope 内串行（与遗留 TaskRunner 的按 chat 串行同口径）
        if task.source == TOPIC_IM_MESSAGE:
            lock = self._scope_locks.setdefault(task.scope or task.target, asyncio.Lock())
            async with lock:
                return await self._dispatch_task(task)
        return await self._dispatch_task(task)

    async def _dispatch_task(self, task: AgentTask) -> list[GatewayEnvelope]:
        """按任务形态分派：外部委托 / LLM 编排 / 单任务执行。"""
        if task.delegated:
            return await self._run_delegated(task)
        if task.orchestrate:
            return await self._orchestrate(task)
        return await self._run_one(task)

    # -- 鉴权 ---------------------------------------------------------------
    def _authorize(self, envelope: EventEnvelope, task: AgentTask) -> GatewayEnvelope | None:
        kernel = self.kernel
        if kernel is None or not getattr(kernel, "enforce_token", False):
            return None
        # schedule.fired 为内核调度器自产的内部可信事件，不经外部入站鉴权
        if envelope.topic == TOPIC_SCHEDULE_FIRED and envelope.source == "gateway.scheduler":
            return None
        try:
            kernel.authorize(envelope, target=task.target or task.scope, op=envelope.topic)
        except PermissionError as exc:
            return self._audit(
                "auth_denied",
                {"topic": envelope.topic, "scope": task.scope, "reason": str(exc), "trace_id": task.trace_id},
            )
        return None

    # -- 三源归一 -----------------------------------------------------------
    def _normalize(self, envelope: EventEnvelope, payload: dict[str, Any]) -> AgentTask | None:
        trace = envelope.correlation_id or str(payload.get("trace_id") or "")
        auth = dict(getattr(envelope, "auth", None) or payload.get("auth") or {})
        if envelope.topic == TOPIC_IM_MESSAGE:
            if envelope.meta.get("gateway") != "wecom":
                return None  # 仅消费 WeComChannel 映射后的标准信封，避免与直连入站双跑
            text = str(payload.get("text") or payload.get("content") or "").strip()
            target = str(payload.get("chatid") or payload.get("target") or "")
            scope = str(envelope.scope or target)
            if not text:
                return None
            attachments = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
            return AgentTask(
                source=TOPIC_IM_MESSAGE,
                text=text,
                scope=scope,
                target=target,
                trace_id=trace,
                job_id=str(payload.get("job_id") or ""),
                auth=auth,
                user=str(payload.get("user") or ""),
                chattype=str(payload.get("chattype") or "single"),
                msgid=str(payload.get("msgid") or ""),
                attachments=[item for item in attachments if isinstance(item, dict)],
            )

        if envelope.topic == TOPIC_SCHEDULE_FIRED:
            sched = payload.get("schedule") if isinstance(payload.get("schedule"), dict) else {}
            if payload.get("kind") in ("job", "script_job") or sched.get("kind") in ("job", "script_job"):
                return None  # 脚本/登记制任务由专用 JobRunner 执行
            mode = str(payload.get("mode") or sched.get("mode") or "")
            prompt = str(payload.get("prompt") or sched.get("prompt") or payload.get("task") or "").strip()
            if not prompt:
                return None
            job_id = str(payload.get("job_id") or sched.get("job_id") or "")
            target = str(payload.get("target") or sched.get("target") or "")
            scope = str(
                payload.get("scope")
                or sched.get("scope")
                or envelope.scope
                or (target if mode == "steer" and target else "")
                or f"scheduler:{job_id}"
            )
            return AgentTask(
                source=TOPIC_SCHEDULE_FIRED,
                text=prompt,
                scope=scope,
                target=target,
                trace_id=trace,
                job_id=job_id,
                auth=auth,
                steer_mode=mode == "steer",
            )

        # TOPIC_AGENT_REQUEST
        text = str(payload.get("task") or payload.get("prompt") or payload.get("text") or "").strip()
        scope = str(
            envelope.scope  # type: ignore[attr-defined]
            or payload.get("scope")
            or payload.get("session_id")
            or payload.get("target")
            or ""
        )
        target = str(payload.get("target") or "")
        subtasks = payload.get("subtasks") if isinstance(payload.get("subtasks"), list) else []
        return AgentTask(
            source=TOPIC_AGENT_REQUEST,
            text=text,
            scope=scope,
            target=target,
            trace_id=trace,
            job_id=str(payload.get("job_id") or ""),
            auth=auth,
            delegated=bool(payload.get("delegated")),
            parent_trace_id=str(payload.get("parent_trace_id") or ""),
            subtask_id=str(payload.get("subtask_id") or ""),
            orchestrate=bool(payload.get("orchestrate") or subtasks),
            subtasks=[str(x) for x in subtasks if str(x).strip()],
        )

    # -- 会话执行 -----------------------------------------------------------
    def _consume_session_capabilities(self, task: AgentTask) -> tuple[str, list[str], bool]:
        """消费 steer / compact / 队列任务，使 SessionOps 状态真实生效。"""
        if self.session_ops is None:
            return task.text, [], False
        store = self.session_ops.store
        steers = store.pop_steers(task.scope)
        compact = store.consume_compact(task.scope)
        text = task.text
        if not text:
            queued = store.pop_task(task.scope)
            if isinstance(queued, dict):
                text = str(queued.get("task") or queued.get("text") or queued.get("prompt") or "")
            elif queued is not None:
                text = str(queued)
        if task.steer_mode:
            steers.append(task.text)
            text = "\n".join(steers)
        elif steers:
            text = "\n".join([*steers, text]) if text else "\n".join(steers)
        return text, steers, compact

    async def _run_one(self, task: AgentTask, *, notify: bool | None = None) -> list[GatewayEnvelope]:
        text, steers, compact = self._consume_session_capabilities(task)
        if not text:
            return [self._audit("task_text_missing", {"topic": task.source, "scope": task.scope})]
        auth = self._effective_auth(task)
        try:
            result = await self.runner(text, self.cfg, scope=task.scope, **self._im_kwargs(task))
        except Exception as exc:  # noqa: BLE001 - handler 异常不得拖垮总线
            logger.warning("gateway agent 执行异常：%s", exc)
            return [
                GatewayEnvelope(
                    topic=TOPIC_TASK_ERROR,
                    payload={
                        "error": f"{type(exc).__name__}: {exc}",
                        "source": task.source,
                        "scope": task.scope,
                        "trace_id": task.trace_id,
                        "job_id": task.job_id,
                    },
                    source=self.name,
                    correlation_id=task.trace_id,
                    scope=task.scope,
                    event_kind="task.error",
                    auth=auth,
                ),
                self._audit("agent_error", {"scope": task.scope, "reason": str(exc), "trace_id": task.trace_id}),
            ]
        out = [
            GatewayEnvelope(
                topic=TOPIC_TASK_COMPLETED,
                payload={
                    "result": str(result),
                    "source": task.source,
                    "scope": task.scope,
                    "trace_id": task.trace_id,
                    "job_id": task.job_id,
                    "steers": steers,
                    "compact": compact,
                    "subtask_id": task.subtask_id,
                },
                source=self.name,
                correlation_id=task.trace_id,
                scope=task.scope,
                event_kind="task.completed",
                auth=auth,
            )
        ]
        # 会话内结果：企微来源带 msgid 时用遗留 agent.result 收口原气泡（进度气泡里
        # 已经流式显示过答案，再走 outbound.notify 会重复发一遍）；没有会话上下文
        # （调度器/外部请求等）才走 outbound.notify 白名单出口。
        if not self._deliver_session_result(task, str(result)) and (self.notify if notify is None else notify):
            if task.target:
                out.append(self._notify(task, str(result), auth))
        return out

    def _deliver_session_result(self, task: AgentTask, text: str) -> bool:
        """会话内直投（与遗留 TaskRunner 同口径）：agent.result → 企微桥收口气泡。"""
        if self.im_factory is None or task.source != TOPIC_IM_MESSAGE or not task.msgid:
            return False
        from .contract import AgentResult

        self.bus.emit(TOPIC_AGENT_RESULT, AgentResult(msgid=task.msgid, text=text))
        return True

    def _im_kwargs(self, task: AgentTask) -> dict[str, Any]:
        """im.message 来源且已注入通道工厂时，补「会话交互通道 + 进度回调」。

        没有这一步，网关接管的会话里 ask_user_question / send_user_file 会退化成
        「当前会话不支持与用户交互（没有 IM 通道）」，进度气泡也全哑。
        """
        if self.im_factory is None or task.source != TOPIC_IM_MESSAGE or not task.target:
            return {}
        from ..im.base import InboundMessage, MediaRef

        try:
            attachments = [MediaRef(**item) for item in task.attachments]
        except Exception:  # noqa: BLE001 - 附件字段不合规时不带附件，别把任务打挂
            attachments = []
        msg = InboundMessage(
            chat=task.target,
            user=task.user,
            text=task.text,
            task=task.text,
            msgid=task.msgid or task.trace_id,
            chattype=task.chattype or "single",
            attachments=attachments,
        )
        try:
            im = self.im_factory(msg)
        except Exception as exc:  # noqa: BLE001 - 通道构造失败时降级为无通道
            logger.warning("gateway 会话通道构造失败：%s", exc)
            im = None
        return {"im": im, "on_progress": self._progress_cb(task), "attachments": attachments}

    def _progress_cb(self, task: AgentTask):
        """进度回调：走遗留同款 agent.progress 事件，企微气泡照常刷新。"""
        if not task.msgid:
            return None
        loop = asyncio.get_running_loop()

        def on_progress(event: dict[str, Any]) -> None:
            from .contract import AgentEvent

            loop.call_soon_threadsafe(self.bus.emit, TOPIC_AGENT_PROGRESS, AgentEvent(msgid=task.msgid, event=event))

        return on_progress

    def _effective_auth(self, task: AgentTask) -> dict[str, Any]:
        if task.auth:
            return dict(task.auth)
        if self.runtime_token:
            return {"token": self.runtime_token}
        kernel = self.kernel
        if kernel is not None:
            # 内部事件（如 schedule.fired）无外部 auth 时，复用渠道 runtime token 作为出站身份
            if getattr(kernel, "runtime_token", ""):
                return {"token": kernel.runtime_token}
            for rec in getattr(kernel, "plugins", {}).values():
                plugin = getattr(rec, "plugin", rec)
                token = getattr(plugin, "runtime_token", "")
                if token:
                    return {"token": token}
        return {}

    def _notify(self, task: AgentTask, text: str, auth: dict[str, Any]) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_OUTBOUND_NOTIFY,
            payload={
                "text": text,
                "target": task.target,
                "chatid": task.target,
                "job_id": task.job_id,
                "trace_id": task.trace_id,
                "auth": auth,
            },
            source=self.name,
            correlation_id=task.trace_id,
            scope=task.scope,
            event_kind="outbound.notify",
            auth=auth,
        )

    # -- LLM 并发委托 + 汇总 -------------------------------------------------
    async def _orchestrate(self, task: AgentTask) -> list[GatewayEnvelope]:
        if task.subtasks:
            subtasks = task.subtasks
        elif self.planner is not None:
            subtasks = await self.planner(task.text)
        else:
            subtasks = await _default_planner(task.text, self.runner, self.cfg, task.scope)
        if len(subtasks) < 2:
            return await self._run_one(task)

        auth = self._effective_auth(task)
        delegate_target = task.target or task.scope
        self._delegations[task.trace_id] = []
        self._orch_expected[task.trace_id] = len(subtasks)
        wait = asyncio.get_running_loop().create_future()
        self._orch_waits[task.trace_id] = wait
        for idx, sub in enumerate(subtasks):
            child_trace = f"{task.trace_id}:{idx}"
            await self.bus.publish(
                GatewayEnvelope(
                    topic=TOPIC_AGENT_REQUEST,
                    payload={
                        "task": sub,
                        "scope": task.scope,
                        "target": delegate_target,
                        "delegated": True,
                        "parent_trace_id": task.trace_id,
                        "subtask_id": child_trace,
                        "auth": auth,
                    },
                    source=self.name,
                    correlation_id=child_trace,
                    target=delegate_target,
                    scope=task.scope,
                    event_kind="agent.request",
                    auth=auth,
                    meta={"gateway_hop": "delegate"},
                )
            )
        try:
            await asyncio.wait_for(wait, timeout=self.delegate_timeout)
        except asyncio.TimeoutError:  # noqa: BLE001 - 子委托超时则按已收齐结果汇总
            logger.warning("gateway 并发委托等待超时：trace=%s", task.trace_id)
        finally:
            self._orch_waits.pop(task.trace_id, None)
            self._orch_expected.pop(task.trace_id, None)
        results = self._delegations.pop(task.trace_id, [])
        summary = "汇总（{} 项）：\n".format(len(results)) + "\n".join(
            f"- {r['subtask_id']}: {r['result']}" for r in results
        )
        out = [
            GatewayEnvelope(
                topic=TOPIC_TASK_COMPLETED,
                payload={
                    "kind": "summary",
                    "result": summary,
                    "results": results,
                    "delegated_count": len(results),
                    "source": task.source,
                    "scope": task.scope,
                    "trace_id": task.trace_id,
                    "job_id": task.job_id,
                },
                source=self.name,
                correlation_id=task.trace_id,
                scope=task.scope,
                event_kind="task.completed",
                auth=auth,
            )
        ]
        if self.notify and task.target:
            out.append(self._notify(task, summary, auth))
        return out

    async def _run_delegated(self, task: AgentTask) -> list[GatewayEnvelope]:
        out = await self._run_one(task, notify=False)
        for env in out:
            if env.topic == TOPIC_TASK_COMPLETED:
                self._delegations.setdefault(task.parent_trace_id, []).append(
                    {
                        "subtask_id": task.subtask_id,
                        "result": env.payload.get("result", ""),
                        "trace_id": task.trace_id,
                    }
                )
        expected = self._orch_expected.get(task.parent_trace_id, 0)
        collected = self._delegations.get(task.parent_trace_id, [])
        wait = self._orch_waits.get(task.parent_trace_id)
        if wait is not None and not wait.done() and len(collected) >= expected:
            wait.set_result(None)
        return out

    def _audit(self, kind: str, detail: dict[str, Any]) -> GatewayEnvelope:
        return GatewayEnvelope(
            topic=TOPIC_GATEWAY_AUDIT,
            payload={"kind": kind, "plugin": self.name, **detail},
            source=self.name,
            event_kind="gateway.audit",
        )
