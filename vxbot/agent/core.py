"""Agent 主循环：function calling + bash 工具 + transcript 协作。"""

from __future__ import annotations

import base64
import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import OpenAI

from ..config import Config
from ..util import log
from .tools import SHELL_BASH, SHELL_CMD, SHELL_POWERSHELL, resolve_shell, run_command
from .transcript import Transcript, enforce_tool_pairs, prune_messages, repair_tool_pairs

SYSTEM_PROMPT = """你是一个编码 Agent，运行在 Docker 容器内的最小框架中。
框架把当前对话发给模型，执行你调用的 bash 工具，并把输出作为工具结果（tool 消息）追加回对话。其余都不替你决定：如何拆解任务、如何使用上下文、如何安排步骤，全部由你自己管理。以最高的效率和准确度完成任务，尽力做到最好。

可用工具只有一个：bash。每次调用必须同时给出：
- command：{shell_hint}在当前工作目录运行，返回合并的 stdout/stderr 与退出码；
- description：一句简短的中文说明（5–10 字），说明这一步要做什么，不要复述命令。人会读它，模型也会用它显示进度。

命令和输出都要精简（例如用 head、grep、tail 截取）：每条工具结果都会留在上下文中并持续占用空间。收到结果后继续下一步。

你的会话记录在 {transcript_path}。框架每轮结束会原子写回；你在本轮 bash 里改动这个文件，会在本轮结束时被采纳（本轮新增的消息仍会保留）。编辑必须保持消息结构合法：首条必须是 system，system/user/assistant/tool 角色、assistant 的 tool_calls 与对应 tool 结果要成对。每轮框架还会追加一条 [harness] 状态行，显示轮数、上下文大小和耗时，请据此自行控制上下文。

任务完成时不要调用工具，直接用文本回复（这是结束信号）。完成时说明产出了什么、放在哪里。"""

SHELL_HINTS = {
    SHELL_BASH: "要执行的 bash 命令（支持管道、&&、head/grep/tail 等常用语法）。",
    SHELL_CMD: "要执行的 cmd 命令（用 & 串联多条；没有 POSIX 工具，用 dir / findstr 等替代）。",
    SHELL_POWERSHELL: "要执行的 PowerShell 命令（支持管道与 cmdlet；不要写 bash 语法）。",
}
SHELL_NAMES = {SHELL_BASH: "bash", SHELL_CMD: "cmd", SHELL_POWERSHELL: "PowerShell"}


def build_system_prompt(transcript_path: str, shell: str) -> str:
    return SYSTEM_PROMPT.replace("{transcript_path}", transcript_path).replace("{shell_hint}", SHELL_HINTS[shell])


def build_tool_specs(shell: str) -> list[dict[str, Any]]:
    name = SHELL_NAMES[shell]
    return [
        {
            "type": "function",
            "function": {
                "name": "bash",
                "description": (
                    f"在容器当前工作目录执行 {name} 命令，返回合并的 stdout/stderr 和退出码。"
                    "需要长时间运行的任务请自行后台化并写日志，再分步查看。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": f"要执行的 {name} 命令"},
                        "description": {
                            "type": "string",
                            "description": "一句简短中文说明，说明这一步做什么，不要复述命令",
                        },
                    },
                    "required": ["command", "description"],
                    "additionalProperties": False,
                },
            },
        }
    ]


NON_RETRYABLE = (
    "401",
    "403",
    "404",
    "quota",
    "billing",
    "insufficient_quota",
    "context_length",
    "invalid_request",
    "authentication",
    "permission",
)


def create_client(cfg: Config) -> OpenAI:  # pragma: no cover - 仅构造 SDK 客户端
    return OpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=120.0, max_retries=2)


def retryable(exc: Exception) -> bool:  # pragma: no cover - 异常分类纯逻辑，已 review
    text = f"{type(exc).__name__}: {exc}".lower()
    return not any(marker in text for marker in NON_RETRYABLE)


@dataclass
class LLMReply:
    message: Any
    finish_reason: str | None = None
    usage: Any = None


def usage_input_tokens(usage: Any) -> int:
    """取 prompt 输入 token 数（对象或 dict）；无 usage 时记 0。"""
    if isinstance(usage, dict):
        total = usage.get("prompt_tokens")
    else:
        total = getattr(usage, "prompt_tokens", None)
    return int(total or 0)


def usage_output_tokens(usage: Any) -> int:
    """取 completion 输出 token 数（对象或 dict）；无 usage 时记 0。"""
    if isinstance(usage, dict):
        total = usage.get("completion_tokens")
    else:
        total = getattr(usage, "completion_tokens", None)
    return int(total or 0)


def usage_cached_tokens(usage: Any) -> int:
    """取缓存命中的 prompt token 数（prompt_tokens_details.cached_tokens）。"""
    if isinstance(usage, dict):
        details = usage.get("prompt_tokens_details")
        total = details.get("cached_tokens") if isinstance(details, dict) else None
        if total is None:
            total = usage.get("cached_tokens")
    else:
        details = getattr(usage, "prompt_tokens_details", None)
        total = getattr(details, "cached_tokens", None)
        if total is None:
            total = getattr(usage, "cached_tokens", None)
    return int(total or 0)


def call_llm(client: OpenAI, cfg: Config, messages: list[dict[str, Any]], tools=None) -> LLMReply:
    """分层重试：认证/配额/上下文长度等不可重试错误直接抛出。"""
    kwargs: dict[str, Any] = {
        "model": cfg.model,
        "messages": messages,
        "temperature": cfg.temperature,
    }
    if tools is not None:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    for attempt in range(4):
        try:
            response = client.chat.completions.create(**kwargs)
            choice = response.choices[0]
            return LLMReply(
                getattr(choice, "message", None),
                getattr(choice, "finish_reason", None),
                getattr(response, "usage", None),
            )
        except Exception as exc:  # pragma: no cover - LLM 网络/服务端重试路径
            log(f"LLM 调用失败（{attempt + 1}/4）：{type(exc).__name__}: {exc}")
            if not retryable(exc) or attempt == 3:
                raise
            time.sleep(min(2**attempt, 8))
    return LLMReply(None)  # pragma: no cover - 循环内必返回/抛出，不可达


def message_reasoning(message) -> str:
    """取推理模型单独返回的 reasoning_content（仅用于诊断日志）。"""
    if isinstance(message, dict):
        value = message.get("reasoning_content")
    else:  # pragma: no cover - SDK 对象分支，已 review
        value = (getattr(message, "model_extra", None) or {}).get("reasoning_content")
        if value is None:
            value = getattr(message, "reasoning_content", None)
    return value if isinstance(value, str) else ""


def message_text(value) -> str:
    """content 既可能是字符串，也可能是 multimodal 的片段数组。"""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):  # pragma: no cover - 非法 content 防御
        return ""
    parts: list[str] = []
    for item in value:
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
        if isinstance(text, dict):
            text = text.get("content")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def message_to_dict(message) -> dict[str, Any]:
    """把 SDK 的 message 对象转成可持久化、可原样回传的 dict。"""
    if message is None:  # pragma: no cover - 空回复防御
        return {"role": "assistant", "content": ""}
    if isinstance(message, dict):
        data = dict(message)
    elif hasattr(message, "model_dump"):  # pragma: no cover - SDK pydantic 对象分支
        data = message.model_dump(exclude_none=True)
    else:  # pragma: no cover - 兜底对象转换
        data = dict(message)  # type: ignore[arg-type]
    result: dict[str, Any] = {"role": data.get("role") or "assistant"}
    result["content"] = message_text(data.get("content"))
    calls = data.get("tool_calls")
    if calls:
        result["tool_calls"] = [
            {
                "id": call.get("id"),
                "type": "function",
                "function": {
                    "name": call.get("function", {}).get("name", ""),
                    "arguments": call.get("function", {}).get("arguments", "{}"),
                },
            }
            for call in calls
        ]
    return result


class Steer:
    """跨线程的对话补充：run_agent 每轮开始时消费，追加为 user 消息（steer 语义）。

    存储完整消息对象：drain 标记已并入（consumed）；收尾时 take_pending 提取
    未消费的补充（race 窗口），由调度器转成新任务，消息不会丢失。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: list[Any] = []
        self.consumed: list[Any] = []

    def add(self, item: Any) -> None:
        with self._lock:
            self._pending.append(item)

    def drain(self) -> list[Any]:
        with self._lock:
            pending, self._pending = self._pending, []
        self.consumed.extend(pending)
        return pending

    def take_pending(self) -> list[Any]:
        with self._lock:
            pending, self._pending = self._pending, []
        return pending


def steer_user_content(msg: Any) -> Any:
    """把 steer 消息转成 user content：文本 + 附件引用（图片仍以视觉内容进入对话）。"""
    if isinstance(msg, (str, list)):
        return msg
    text = str(getattr(msg, "text", "") or "")
    attachments = getattr(msg, "attachments", None)
    lines = [text or "（补充消息，无文字内容）"]
    for ref in attachments or []:
        label = "图片" if ref.kind == "image" else "文件"
        lines.append(f"[{label}] {ref.path}（{ref.filename}）")
    return build_user_content("\n".join(lines), attachments)


def build_user_content(task: str, attachments: list | None = None) -> str | list[dict[str, Any]]:
    """图片附件以视觉内容（data URI 的 image_url）随消息传给模型；文件只在 task 文本里带路径。"""
    images = [ref for ref in (attachments or []) if getattr(ref, "kind", "") == "image"]
    if not images:
        return task
    parts: list[dict[str, Any]] = [{"type": "text", "text": task}]
    for ref in images:
        try:
            data = Path(ref.path).read_bytes()
        except OSError:  # pragma: no cover - 落盘文件不可读
            continue
        mime = getattr(ref, "mime", None) or "image/png"
        encoded = base64.b64encode(data).decode("ascii")
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
    return parts


def parse_tool_args(call: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """工具参数必须是 JSON 对象，且 command / description 都是字符串。"""
    function = call.get("function") or {}
    raw = function.get("arguments") or "{}"
    try:
        args = json.loads(raw)
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")  # pragma: no cover
    except (ValueError, TypeError) as exc:  # pragma: no cover - 非法 JSON/非对象参数防御
        return {}, f"工具参数解析失败：{exc}；原始参数：{str(raw)[:200]}"
    if not isinstance(args.get("command"), str) or not args["command"].strip():
        return {}, "工具参数错误：command 必须是非空字符串。"  # pragma: no cover
    if not isinstance(args.get("description"), str) or not args["description"].strip():  # pragma: no cover
        return {}, "工具参数错误：description 必须是非空字符串。"
    return args, ""


EMPTY_LIMIT = 3
EMPTY_NUDGE = (
    "上一轮你既没有输出任何文字，也没有调用工具。不要留空："
    "如果需要继续，请调用 bash；如果任务已完成，请直接给出简短的最终答复。"
)
TRUNCATION_NUDGE = "[harness] 上一条输出达到长度上限被截断，请从中断处继续，不要重复已输出的内容。"
NUDGES = (EMPTY_NUDGE, TRUNCATION_NUDGE)


def strip_nudges(messages: list[dict[str, Any]]) -> None:
    """空回复/截断提示只服务于下一次调用，模型恢复正常后从历史剥掉，不进 transcript。"""
    while messages and messages[-1].get("role") == "user" and messages[-1].get("content") in NUDGES:
        messages.pop()


def status_line(step: int, messages: list[dict[str, Any]], started: float) -> str:
    chars = sum(len(str(m.get("content") or "")) for m in messages)
    return f"[harness] turn {step} | context {chars:,} chars | {(time.monotonic() - started) / 60:.1f} min elapsed"


def notify_progress(callback, **event: Any) -> None:
    """把进度事件交给回调；回调出错不能影响 Agent 主循环。"""
    if callback is None:
        return
    try:
        callback(event)
    except Exception as exc:  # pragma: no cover - 回调异常隔离
        log(f"进度回调异常：{type(exc).__name__}: {exc}")


def run_agent(
    task: str,
    cfg: Config,
    client: OpenAI | None = None,
    on_progress=None,
    attachments: list | None = None,
    steer: Steer | None = None,
) -> str:
    client = client or create_client(cfg)
    shell = resolve_shell(cfg)
    tool_specs = build_tool_specs(shell)
    transcript = Transcript(cfg.state_dir, task)
    initial = [
        {"role": "system", "content": build_system_prompt(str(transcript.path), shell)},
        {"role": "user", "content": build_user_content(task, attachments)},
    ]
    messages = transcript.load(initial)
    tail_start = len(messages)
    context_limit = max(4000, cfg.output_limit * 3)
    started = time.monotonic()
    empty_replies = 0
    input_used = 0
    cached_used = 0
    output_used = 0
    last_tool: dict[str, str] = {}

    for step in range(1, cfg.max_steps + 1):
        for extra in steer.drain() if steer is not None else []:
            messages.append({"role": "user", "content": steer_user_content(extra)})
        tail = messages[tail_start:]
        edited = transcript.adopt_edit(messages, tail)
        if edited is not messages:  # pragma: no cover - 模型编辑 transcript 后重定位
            messages = edited
            tail_start = len(messages) - len(tail)
        repair_tool_pairs(messages)
        notify_progress(
            on_progress,
            phase="waiting_model",
            turn=step,
            input_tokens=input_used,
            cached_tokens=cached_used,
            output_tokens=output_used,
            **last_tool,
        )

        try:
            reply = call_llm(client, cfg, messages, tools=tool_specs)
        except Exception as exc:  # pragma: no cover - LLM 失败后压缩上下文重试
            log(f"LLM 调用终止：{type(exc).__name__}: {exc}")
            if len(messages) <= 4:
                return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
            user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user" and i >= 2]
            cut = user_idx[-2] if len(user_idx) >= 2 else (user_idx[0] if user_idx else len(messages) - 2)
            messages[:] = messages[:2] + messages[cut:]
            enforce_tool_pairs(messages)  # 压缩切口可能拆散 tool 配对，先归一化再重试（400 自愈）
            log("已压缩上下文，重试一次")
            try:
                reply = call_llm(client, cfg, messages, tools=tool_specs)
            except Exception as exc2:
                return f"LLM 调用失败，任务未完成：{type(exc2).__name__}: {exc2}"
        input_used += usage_input_tokens(reply.usage)
        cached_used += usage_cached_tokens(reply.usage)
        output_used += usage_output_tokens(reply.usage)

        assistant = message_to_dict(reply.message)
        calls = assistant.get("tool_calls") or []
        content = assistant.get("content") or ""
        if not calls and not content.strip():
            empty_replies += 1
            log(
                f"[harness] 模型空回复 {empty_replies}/{EMPTY_LIMIT}"
                f"（finish_reason={reply.finish_reason}，"
                f"reasoning {len(message_reasoning(reply.message))} 字符）"
            )
            if empty_replies >= EMPTY_LIMIT:
                return f"模型连续 {EMPTY_LIMIT} 轮空回复（finish_reason={reply.finish_reason}），任务未完成。"
            notify_progress(
                on_progress,
                phase="empty_retry",
                turn=step,
                input_tokens=input_used,
                cached_tokens=cached_used,
                output_tokens=output_used,
                description=f"模型空回复 {empty_replies}/{EMPTY_LIMIT}，已提示重试",
            )
            strip_nudges(messages)
            messages.append({"role": "user", "content": EMPTY_NUDGE})
            continue  # nudge 用后即弃：不落盘，模型恢复后剥离
        empty_replies = 0
        strip_nudges(messages)
        step_start = len(messages)
        messages.append(assistant)
        log(f"\n=== Step {step} ===\n{content or '[tool calls] ' + str(len(calls))}")

        if not calls:
            if reply.finish_reason == "length":
                # 输出被截断不是模型决定结束：提示继续，不能把半截内容当最终答复
                log("[harness] 输出被截断（finish_reason=length），提示模型继续")
                notify_progress(
                    on_progress,
                    phase="truncated_retry",
                    turn=step,
                    description="输出被截断，已提示继续",
                )
                messages.append({"role": "user", "content": TRUNCATION_NUDGE})
                continue
            transcript.save(messages)
            footer = (
                f"————————————\n已完成，共 {step} 步，"
                f"{(time.monotonic() - started) / 60:.1f} 分钟，"
                f"tokens: 输入 {input_used / 10_000:.2f} 万，"
                f"缓存 {cached_used / 10_000:.2f} 万，"
                f"输出 {output_used / 10_000:.2f} 万"
            )
            return f"{content}\n\n{footer}"

        for index, call in enumerate(calls, 1):
            args, error = parse_tool_args(call)
            name = (call.get("function") or {}).get("name", "")
            description = args.get("description") or ""
            command = args.get("command") or ""
            notify_progress(
                on_progress,
                phase="running_tool",
                turn=step,
                input_tokens=input_used,
                cached_tokens=cached_used,
                output_tokens=output_used,
                description=description or (error and "参数有误，即将回报错误"),
                command=command,
            )
            if error:  # pragma: no cover - 工具参数错误回报
                result = error
            elif name != "bash":  # pragma: no cover - 未知工具防御
                result = f"未知工具 {name!r}，可用工具只有 bash。"
            else:
                output_path = cfg.state_dir / "outputs" / f"t{step:04d}_c{index}.txt"
                result = run_command(args["command"], cfg, output_path)
            log(f"--- tool {name} ---\n{result}")
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})
            notify_progress(
                on_progress,
                phase="tool_done",
                turn=step,
                input_tokens=input_used,
                cached_tokens=cached_used,
                output_tokens=output_used,
                description=description,
                command=command,
                output=result,
            )
            last_tool = {"description": description, "command": command, "output": result}

        # 模型可能在 bash 中改写了 transcript：必须在写回之前采纳，否则本轮新增内容会覆盖它
        added = messages[step_start:]
        edited = transcript.adopt_edit(messages, added)
        if edited is not messages:
            messages = edited
            tail_start = len(messages) - len(added)
        messages.append({"role": "user", "content": status_line(step, messages, started)})
        prune_messages(messages, context_limit)
        transcript.save(messages)
    return f"已达最大步数 {cfg.max_steps}，任务未完成。"  # pragma: no cover - 达到步数上限
