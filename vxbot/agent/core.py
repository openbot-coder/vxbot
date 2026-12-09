"""Agent 主循环：function calling + bash 工具 + transcript 协作。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from openai import OpenAI

from ..config import Config
from ..util import log
from .tools import run_bash
from .transcript import Transcript, prune_messages, repair_tool_pairs

SYSTEM_PROMPT = """你是一个编码 Agent，运行在 Docker 容器内的最小框架中。
框架把当前对话发给模型，执行你调用的 bash 工具，并把输出作为工具结果（tool 消息）追加回对话。其余都不替你决定：如何拆解任务、如何使用上下文、如何安排步骤，全部由你自己管理。以最高的效率和准确度完成任务，尽力做到最好。

可用工具只有一个：bash。每次调用必须同时给出：
- command：要执行的 shell 命令，在当前工作目录运行，返回合并的 stdout/stderr 与退出码；
- description：一句简短的中文说明（5–10 字），说明这一步要做什么，不要复述命令。人会读它，模型也会用它显示进度。

命令和输出都要精简（例如用 head、grep、tail 截取）：每条工具结果都会留在上下文中并持续占用空间。收到结果后继续下一步。

你的会话记录在 {transcript_path}。框架每轮结束会原子写回；你在本轮 bash 里改动这个文件，会在本轮结束时被采纳（本轮新增的消息仍会保留）。编辑必须保持消息结构合法：首条必须是 system，system/user/assistant/tool 角色、assistant 的 tool_calls 与对应 tool 结果要成对。每轮框架还会追加一条 [harness] 状态行，显示轮数、上下文大小和耗时，请据此自行控制上下文。

任务完成时不要调用工具，直接用文本回复（这是结束信号）。完成时说明产出了什么、放在哪里。"""

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "在容器当前工作目录执行 shell 命令，返回合并的 stdout/stderr 和退出码。"
                "需要长时间运行的任务请自行后台化并写日志，再分步查看。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 shell 命令"},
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


def create_client(cfg: Config) -> OpenAI:
    return OpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=120.0, max_retries=2)


def retryable(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return not any(marker in text for marker in NON_RETRYABLE)


@dataclass
class LLMReply:
    message: Any
    finish_reason: str | None = None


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
            return LLMReply(getattr(choice, "message", None), getattr(choice, "finish_reason", None))
        except Exception as exc:
            log(f"LLM 调用失败（{attempt + 1}/4）：{type(exc).__name__}: {exc}")
            if not retryable(exc) or attempt == 3:
                raise
            time.sleep(min(2**attempt, 8))
    return LLMReply(None)


def message_reasoning(message) -> str:
    """取推理模型单独返回的 reasoning_content（仅用于诊断日志）。"""
    if isinstance(message, dict):
        value = message.get("reasoning_content")
    else:
        value = (getattr(message, "model_extra", None) or {}).get("reasoning_content")
        if value is None:
            value = getattr(message, "reasoning_content", None)
    return value if isinstance(value, str) else ""


def message_text(value) -> str:
    """content 既可能是字符串，也可能是 multimodal 的片段数组。"""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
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
    if message is None:
        return {"role": "assistant", "content": ""}
    if isinstance(message, dict):
        data = dict(message)
    elif hasattr(message, "model_dump"):
        data = message.model_dump(exclude_none=True)
    else:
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


def parse_tool_args(call: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """工具参数必须是 JSON 对象，且 command / description 都是字符串。"""
    function = call.get("function") or {}
    raw = function.get("arguments") or "{}"
    try:
        args = json.loads(raw)
        if not isinstance(args, dict):
            raise ValueError("参数必须是 JSON 对象")
    except (ValueError, TypeError) as exc:
        return {}, f"工具参数解析失败：{exc}；原始参数：{str(raw)[:200]}"
    if not isinstance(args.get("command"), str) or not args["command"].strip():
        return {}, "工具参数错误：command 必须是非空字符串。"
    if not isinstance(args.get("description"), str) or not args["description"].strip():
        return {}, "工具参数错误：description 必须是非空字符串。"
    return args, ""


EMPTY_LIMIT = 3
EMPTY_NUDGE = (
    "上一轮你既没有输出任何文字，也没有调用工具。不要留空："
    "如果需要继续，请调用 bash；如果任务已完成，请直接给出简短的最终答复。"
)


def status_line(step: int, messages: list[dict[str, Any]], started: float) -> str:
    chars = sum(len(str(m.get("content") or "")) for m in messages)
    return f"[harness] turn {step} | context {chars:,} chars | {(time.monotonic() - started) / 60:.1f} min elapsed"


def notify_progress(callback, **event: Any) -> None:
    """把进度事件交给回调；回调出错不能影响 Agent 主循环。"""
    if callback is None:
        return
    try:
        callback(event)
    except Exception as exc:
        log(f"进度回调异常：{type(exc).__name__}: {exc}")


def run_agent(
    task: str,
    cfg: Config,
    client: OpenAI | None = None,
    on_progress=None,
) -> str:
    client = client or create_client(cfg)
    transcript = Transcript(cfg.state_dir, task)
    initial = [
        {"role": "system", "content": SYSTEM_PROMPT.replace("{transcript_path}", str(transcript.path))},
        {"role": "user", "content": task},
    ]
    messages = transcript.load(initial)
    tail_start = len(messages)
    context_limit = max(4000, cfg.output_limit * 3)
    started = time.monotonic()
    empty_replies = 0
    last_tool: dict[str, str] = {}

    for step in range(1, cfg.max_steps + 1):
        tail = messages[tail_start:]
        edited = transcript.adopt_edit(messages, tail)
        if edited is not messages:
            messages = edited
            tail_start = len(messages) - len(tail)
        repair_tool_pairs(messages)
        notify_progress(on_progress, phase="waiting_model", turn=step, **last_tool)

        try:
            reply = call_llm(client, cfg, messages, tools=TOOL_SPECS)
        except Exception as exc:
            log(f"LLM 调用终止：{type(exc).__name__}: {exc}")
            if len(messages) <= 4:
                return f"LLM 调用失败，任务未完成：{type(exc).__name__}: {exc}"
            user_idx = [i for i, m in enumerate(messages) if m.get("role") == "user" and i >= 2]
            cut = user_idx[-2] if len(user_idx) >= 2 else (user_idx[0] if user_idx else len(messages) - 2)
            messages[:] = messages[:2] + messages[cut:]
            log("已压缩上下文，重试一次")
            try:
                reply = call_llm(client, cfg, messages, tools=TOOL_SPECS)
            except Exception as exc2:
                return f"LLM 调用失败，任务未完成：{type(exc2).__name__}: {exc2}"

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
                description=f"模型空回复 {empty_replies}/{EMPTY_LIMIT}，已提示重试",
            )
            messages.append({"role": "user", "content": EMPTY_NUDGE})
            transcript.save(messages)
            continue
        empty_replies = 0
        step_start = len(messages)
        messages.append(assistant)
        log(f"\n=== Step {step} ===\n{content or '[tool calls] ' + str(len(calls))}")

        if not calls:
            transcript.save(messages)
            return content

        for index, call in enumerate(calls, 1):
            args, error = parse_tool_args(call)
            name = (call.get("function") or {}).get("name", "")
            description = args.get("description") or ""
            command = args.get("command") or ""
            notify_progress(
                on_progress,
                phase="running_tool",
                turn=step,
                description=description or (error and "参数有误，即将回报错误"),
                command=command,
            )
            if error:
                result = error
            elif name != "bash":
                result = f"未知工具 {name!r}，可用工具只有 bash。"
            else:
                output_path = cfg.state_dir / "outputs" / f"t{step:04d}_c{index}.txt"
                result = run_bash(args["command"], cfg, output_path)
            log(f"--- tool {name} ---\n{result}")
            messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": result})
            notify_progress(
                on_progress,
                phase="tool_done",
                turn=step,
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
    return f"已达最大步数 {cfg.max_steps}，任务未完成。"
