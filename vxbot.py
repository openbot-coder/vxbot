"""vxbot：单文件 Agent（OpenAI 兼容接口 + function calling + 企业微信 SDK）。

CLI 子命令：
- vxbot init [WORKSPACE]   交互式初始化：绑定大模型提供商与企业微信，验证管理员并配置机器人名称
- vxbot serve             按 config.json + workspace 运行企业微信长连接
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import io
import json
import os
import re
import secrets
import subprocess
import sys
import time
import traceback
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import qrcode
import questionary
from aibot import WSClient, WSClientOptions, generate_req_id
from openai import OpenAI
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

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


@dataclass(frozen=True)
class Config:
    api_key: str
    base_url: str | None
    model: str
    temperature: float
    max_steps: int
    bash_timeout: int
    output_limit: int
    workdir: str
    state_dir: Path
    wecom_bot_id: str
    wecom_secret: str
    wecom_ws_url: str
    wecom_heartbeat: int
    wecom_reconnect_delay: int
    wecom_max_concurrency: int
    wecom_bot_name: str
    wecom_allow_from: str
    wecom_task_timeout: int


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or str(default))
    except ValueError as exc:
        raise SystemExit(f"{name} 必须是整数") from exc


def load_config() -> Config:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("缺少环境变量 OPENAI_API_KEY")
    try:
        temperature = float(os.environ.get("OPENAI_TEMPERATURE") or "0")
    except ValueError as exc:
        raise SystemExit("OPENAI_TEMPERATURE 必须是数字") from exc
    return Config(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=os.environ.get("OPENAI_MODEL") or "gpt-4o-mini",
        temperature=temperature,
        max_steps=env_int("AGENT_MAX_STEPS", 20),
        bash_timeout=env_int("BASH_TIMEOUT", 60),
        output_limit=env_int("AGENT_OUTPUT_LIMIT", 8000),
        workdir=os.environ.get("BASH_WORKDIR") or os.getcwd(),
        state_dir=Path(os.environ.get("AGENT_STATE_DIR") or str(Path.cwd() / ".vxbot")),
        wecom_bot_id=os.environ.get("WECOM_AIBOT_ID", "").strip(),
        wecom_secret=os.environ.get("WECOM_AIBOT_SECRET", "").strip(),
        wecom_ws_url=(os.environ.get("WECOM_WS_URL") or "wss://openws.work.weixin.qq.com").strip(),
        wecom_heartbeat=env_int("WECOM_HEARTBEAT_INTERVAL", 30),
        wecom_reconnect_delay=env_int("WECOM_RECONNECT_DELAY", 5),
        wecom_max_concurrency=env_int("WECOM_MAX_CONCURRENCY", 2),
        wecom_bot_name=os.environ.get("WECOM_BOT_NAME") or "vxbot",
        wecom_allow_from=os.environ.get("WECOM_ALLOW_FROM") or "*",
        wecom_task_timeout=env_int("WECOM_TASK_TIMEOUT", 0),
    )


CONSOLE = Console()
ERR_CONSOLE = Console(stderr=True, highlight=False)


def log(message: str) -> None:
    ERR_CONSOLE.print(message, markup=False, highlight=False)


def prune_messages(messages: list[dict[str, Any]], limit: int) -> None:
    """上下文超限时保留开头与最近若干轮，中间用一条摘要替代。"""
    if len(messages) <= 4 or sum(len(str(m.get("content") or "")) for m in messages) <= limit:
        return
    tail_start = len(messages) - 2
    while tail_start > 2 and messages[tail_start].get("role") == "tool":
        tail_start -= 1  # tail 不能以孤儿 tool 结果开头，否则 API 会 400
    head, tail = messages[:2], messages[tail_start:]
    kept: list[dict[str, Any]] = []
    for msg in reversed(messages[2:tail_start]):
        candidate = [msg] + kept
        if sum(len(str(m.get("content") or "")) for m in head + candidate + tail) > limit:
            break
        kept = candidate
    omitted = tail_start - 2 - len(kept)
    if omitted > 0:
        summary = {"role": "user", "content": f"[已省略 {omitted} 条历史消息以控制上下文。]"}
        messages[:] = head + [summary] + kept + tail
    else:
        messages[:] = head + kept + tail


def truncate(text: str, limit: int, full_path: Path | None = None) -> str:
    """中间截断保留头尾；完整输出落盘并在 Observation 中给出路径。"""
    if len(text) <= limit:
        return text
    half = limit // 2
    note = f"…[已截断 {len(text) - limit} 字符"
    if full_path is not None:
        try:
            full_path.parent.mkdir(parents=True, exist_ok=True)
            full_path.write_text(text, encoding="utf-8")
            note += f"；完整输出：{full_path}"
        except OSError:
            pass
    note += "]…"
    return f"{text[:half]}\n{note}\n{text[-half:]}"


def run_bash(command: str, cfg: Config, full_path: Path | None = None) -> str:
    if not command:
        return "错误：命令为空。"
    try:
        result = subprocess.run(
            command,
            shell=True,
            cwd=cfg.workdir,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=cfg.bash_timeout,
        )
    except subprocess.TimeoutExpired:
        return f"命令超时（{cfg.bash_timeout}s）：{command}"
    except OSError as exc:
        return f"命令启动失败：{exc}"
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode:
        output += f"\n[exit code {result.returncode}]"
    return truncate(output, cfg.output_limit, full_path)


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


def repair_tool_pairs(messages: list[dict[str, Any]]) -> None:
    """模型编辑 transcript 后可能出现孤儿 tool_call，补 NO_RESULT 避免 API 400。"""
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    repaired: list[dict[str, Any]] = []
    for message in messages:
        repaired.append(message)
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                if call.get("id") not in answered:
                    repaired.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.get("id"),
                            "content": "[harness] NO_RESULT：该工具调用没有结果（transcript 编辑后缺失）",
                        }
                    )
    messages[:] = repaired


def valid_messages(value) -> bool:
    if not isinstance(value, list) or not value:
        return False
    for item in value:
        if not isinstance(item, dict) or item.get("role") not in ("system", "user", "assistant", "tool"):
            return False
        if item["role"] == "tool" and not isinstance(item.get("tool_call_id"), str):
            return False
        content = item.get("content")
        if content is not None and not isinstance(content, str):
            return False
        if "tool_calls" in item and not isinstance(item["tool_calls"], list):
            return False
    return True


class Transcript:
    """FreeHand 式会话文件：原子写、last_good 兜底、允许模型自行编辑。"""

    def __init__(self, state_dir: Path, task: str):
        key = hashlib.sha256(task.encode("utf-8")).hexdigest()[:12]
        self.path = state_dir / "transcripts" / f"{key}.json"
        self.good = self.path.with_suffix(".last_good.json")
        self._hash = ""

    def load(self, initial: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for path in (self.path, self.good):
            try:
                payload = path.read_text(encoding="utf-8")
                items = json.loads(payload).get("items")
                if valid_messages(items):
                    self._hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                    return list(items)
            except (OSError, ValueError, TypeError, AttributeError):
                continue
        return initial

    def save(self, messages: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"items": messages}, ensure_ascii=False, indent=2)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(self.path)
        self.good.write_text(payload, encoding="utf-8")
        self._hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def adopt_edit(self, messages: list[dict[str, Any]], tail: list[dict[str, Any]]) -> list[dict[str, Any]]:
        try:
            payload = self.path.read_text(encoding="utf-8")
        except OSError:
            return messages
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if digest == self._hash:
            return messages
        self._hash = digest
        try:
            items = json.loads(payload).get("items")
        except (ValueError, TypeError, AttributeError):
            items = None
        if not valid_messages(items) or items[0].get("role") != "system":
            log("[harness] transcript 编辑格式无效（首条必须是 system），已忽略")
            return messages
        repair_tool_pairs(items)
        log(f"[harness] 已采纳模型对 transcript 的编辑（保留本轮 {len(tail)} 条）")
        return list(items) + tail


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


# ---------------------------------------------------------------------------
# 企业微信智能机器人：官方 wecom-aibot-python-sdk 长连接底座
# ---------------------------------------------------------------------------


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def as_list(value) -> list:
    return value if isinstance(value, list) else []


def wecom_text(body: dict) -> str:
    """从消息回调 body 中提取用户文本（text / mixed / voice）。"""
    body = as_dict(body)
    msgtype = body.get("msgtype", "")
    if msgtype == "text":
        return str(as_dict(body.get("text")).get("content", "")).strip()
    if msgtype == "voice":
        return str(as_dict(body.get("voice")).get("content", "")).strip()
    if msgtype == "mixed":
        parts = []
        for item in as_list(as_dict(body.get("mixed")).get("msg_item")):
            item = as_dict(item)
            if item.get("msgtype") == "text":
                parts.append(str(as_dict(item.get("text")).get("content", "")))
        return " ".join(parts).strip()
    return ""


def wecom_allow_match(allow: str, userid: str) -> bool:
    """allow_from 匹配：* 表示所有人，否则支持逗号分隔的 userid 白名单。"""
    raw = (allow or "*").strip()
    if raw == "*":
        return True
    return userid in {part.strip() for part in raw.split(",") if part.strip()}


def wecom_truncate(text: str, limit: int = 20000) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore") + "\n... [回复已截断]"


TOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/aibot/get_token"
TOKEN_REFRESH_MARGIN = 300


class WeComTokenManager:
    """获取并缓存机器人 OpenAPI Token；有效期 1 天，失败时强制刷新。"""

    def __init__(self, bot_id: str, secret: str, cache_path: Path):
        self.bot_id = bot_id
        self.secret = secret
        self.cache_path = cache_path
        self._token = ""
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self._load_cache()

    def _load_cache(self) -> None:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if data.get("bot_id") == self.bot_id:
                self._token = str(data.get("access_token", ""))
                self._expires_at = float(data.get("expires_at", 0))
        except (OSError, ValueError, TypeError):
            pass

    def _save_cache(self, token: str, expires_in: int) -> None:
        self._token = token
        self._expires_at = time.time() + max(60, expires_in) - TOKEN_REFRESH_MARGIN
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            payload = json.dumps({"bot_id": self.bot_id, "access_token": token, "expires_at": self._expires_at})
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.cache_path)
            try:
                self.cache_path.chmod(0o600)
            except OSError:
                pass
        except OSError as exc:
            log(f"WeCom token 缓存写入失败（不影响使用）：{exc}")

    def _fetch(self) -> str:
        now = int(time.time())
        nonce = secrets.token_hex(16)
        signature = hashlib.sha256((self.secret + self.bot_id + str(now) + nonce).encode("utf-8")).hexdigest()
        payload = json.dumps({"bot_id": self.bot_id, "time": now, "nonce": nonce, "signature": signature}).encode(
            "utf-8"
        )
        request = urllib.request.Request(
            TOKEN_URL, data=payload, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            raise RuntimeError(f"WeCom token 请求失败：{exc}") from exc
        errcode = data.get("errcode")
        errmsg = data.get("errmsg")
        if errcode != 0 or not data.get("access_token"):
            raise RuntimeError(f"WeCom token 获取失败：errcode={errcode}, errmsg={errmsg}")
        self._save_cache(str(data["access_token"]), int(data.get("expires_in", 86400)))
        return self._token

    async def get(self, force: bool = False) -> str:
        """返回有效 token；缓存未过期直接复用，否则刷新（并发安全）。"""
        async with self._lock:
            if not force and self._token and time.time() < self._expires_at:
                return self._token
            return await asyncio.to_thread(self._fetch)


PROGRESS_PHASES = {
    "waiting_model": "等待模型根据上一步结果决定下一步",
    "running_tool": "执行命令",
    "tool_done": "命令执行完成",
    "empty_retry": "模型空回复，提示重试",
}

SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{8,})|((?:token|secret|password|api_key)\s*=\s*[^\s&]+)", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    return SECRET_RE.sub("***", text)


def clip(text: str, limit: int) -> str:
    """压掉换行与多余空白后截断，用于进度消息里的单行摘要。"""
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def format_progress(event: dict[str, Any], started: float) -> str:
    """把 run_agent 的进度事件渲染成一条可读的企微 markdown 摘要。"""
    event = event if isinstance(event, dict) else {}
    phase_key = str(event.get("phase"))
    phase = PROGRESS_PHASES.get(phase_key, "执行中")
    turn = event.get("turn")
    minutes = max(0.0, time.monotonic() - started) / 60
    head = f"仍在执行中（第 {turn} 步，已 {minutes:.1f} 分钟）" if turn else f"仍在执行中（已 {minutes:.1f} 分钟）"
    description = clip(redact_secrets(str(event.get("description") or "")), 80)
    command = clip(redact_secrets(str(event.get("command") or "")).replace("`", "'"), 120)
    output = clip(redact_secrets(str(event.get("output") or "")[-300:]), 300)
    lines = [head, f"- 动作：{phase}"]
    if phase_key == "waiting_model":
        # 说明刚把什么交给了模型、正在等它基于什么做决定
        if command:
            detail = f"- 已回报：`{command}`"
            if description:
                detail += f"（{description}）"
            lines.append(detail)
        if output:
            lines.append(f"- 回报内容：{output}")
        if not command:
            lines.append("- 已提交任务，等待模型给出第一步")
    else:
        if description:
            lines.append(f"- 说明：{description}")
        if command:
            lines.append(f"- 命令：`{command}`")
        if output:
            lines.append(f"- 最近输出：{output}")
    return "\n".join(lines)[:1500]


class StreamSession:
    """一次任务的流式消息会话：单个 stream id 到期前收口换新，任务时长不再被它限制。"""

    def __init__(self, frame, stream_id: str, opened_at: float):
        self.frame = frame
        self.stream_id = stream_id
        self.opened_at = opened_at
        self.switches = 0
        # 进度状态挂在会话上，会话之间并发执行时不会串台
        self.progress_task: asyncio.Task | None = None
        self.pending_progress = ""
        self.last_progress_at = 0.0


class WeComBridge:
    """用官方 wecom-aibot-python-sdk 承载连接；这里只做消息路由、并发隔离与流式回复生命周期。"""

    STREAM_REFRESH_INTERVAL = 8
    STREAM_TTL = 510
    PROGRESS_MIN_INTERVAL = 5.0
    # SDK 只在「已发出、等回执」阶段有 5s 超时；一旦底层 ws.send 卡住（半开连接、代理不断），
    # 所有后续回复都会排在队尾永远不返回，表现为「进度停更、最终结果永远不来」。
    # 因此每条发送都自己加一层硬超时，超时即视为连接假死并重建。
    SEND_TIMEOUT = 20.0
    SEND_FAILURES_BEFORE_RECOVER = 2
    RECONNECT_TIMEOUT = 30.0

    def __init__(self, cfg: Config, client: OpenAI):
        self.cfg = cfg
        self.client = client
        self.sdk = WSClient(
            WSClientOptions(
                bot_id=cfg.wecom_bot_id,
                secret=cfg.wecom_secret,
                reconnect_interval=max(1, cfg.wecom_reconnect_delay) * 1000,
                max_reconnect_attempts=-1,
                heartbeat_interval=max(5, cfg.wecom_heartbeat) * 1000,
                ws_url=cfg.wecom_ws_url,
            )
        )
        self.token_manager = WeComTokenManager(cfg.wecom_bot_id, cfg.wecom_secret, cfg.state_dir / "wecom_token.json")
        self.semaphore = asyncio.Semaphore(max(1, cfg.wecom_max_concurrency))
        self.chat_locks: dict[str, asyncio.Lock] = {}
        self.seen: deque[str] = deque(maxlen=2000)
        self._send_failures = 0
        self._recover_task: asyncio.Task | None = None
        self._register()

    def _now(self) -> float:
        """单一时钟入口，测试里可替换为可控时钟。"""
        return time.monotonic()

    def _register(self) -> None:
        events: dict[str, Any] = {
            "message.text": self._on_text,
            "message.mixed": self._on_text,
            "message.voice": self._on_text,
            "event.enter_chat": self._on_enter,
            "event.disconnected_event": self._on_kicked,
            "connected": self._on_connected,
            "authenticated": self._on_authenticated,
            "disconnected": self._on_disconnected,
            "reconnecting": self._on_reconnecting,
            "error": self._on_error,
        }
        for event, handler in events.items():
            self.sdk.on(event, handler)

    async def run(self) -> None:
        try:
            await self.token_manager.get()
            log("WeCom OpenAPI Token 已就绪（带缓存与过期刷新）")
        except Exception as exc:
            log(f"WeCom Token 预热失败（不影响长连接）：{exc}")
        log(f"WeCom 长连接启动：{self.cfg.wecom_ws_url}")
        await self.sdk.connect()
        cancelled = False
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled = True
        try:
            self.sdk.disconnect()
        except Exception as exc:
            log(f"WeCom 断开异常：{type(exc).__name__}: {exc}")
        if cancelled:
            raise asyncio.CancelledError()

    async def _wait_connected(self, timeout: float = 60.0) -> bool:
        """等待长连接恢复（SDK 自动重连期间），超时返回 False。"""
        deadline = time.monotonic() + timeout
        while True:
            if self.sdk.is_connected:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(1)

    async def _reply(self, frame, content: str, stream_id: str, finish: bool = False, retry: int = 0) -> bool:
        """发送流式回复；断线/假死时等待重连后重试 retry 次（主要用于最终结果）。"""
        text = wecom_truncate(content or "任务已结束，但没有输出。")
        attempts = retry + 1
        for attempt in range(attempts):
            try:
                await self._send_stream(frame, stream_id, text, finish)
                self._send_failures = 0
                return True
            except TimeoutError:
                log(f"WeCom 发送超时（{self.SEND_TIMEOUT:.0f}s 内未回执），连接可能已假死")
                await self._recover_connection()
            except Exception as exc:
                log(f"WeCom 回复失败：{type(exc).__name__}: {exc}")
                await self._recover_connection()
            if attempt + 1 >= attempts:
                return False
            if not self.sdk.is_connected:
                log("WeCom 长连接断开，等待自动重连后重发…")
                if not await self._wait_connected(60.0):
                    log("WeCom 长连接 60 秒内未恢复，放弃本次发送")
                    return False
            await asyncio.sleep(2.0)
        return False

    async def _send_stream(self, frame, stream_id: str, content: str, finish: bool) -> None:
        """单次发送加硬超时：SDK 内部队列卡住时不会把调用方一起拖死。"""
        await asyncio.wait_for(
            self.sdk.reply_stream(frame, stream_id, content, finish=finish),
            timeout=self.SEND_TIMEOUT,
        )

    async def _recover_connection(self) -> None:
        """连续发送无响应时重建长连接，修掉半开连接导致的永久静默。"""
        task = self._recover_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            return
        self._send_failures += 1
        if self._send_failures < self.SEND_FAILURES_BEFORE_RECOVER:
            return
        self._send_failures = 0
        log("WeCom 长连接连续发送无响应，判定连接假死，正在重建…")
        try:
            self.sdk.disconnect()
        except Exception as exc:
            log(f"WeCom 断开异常：{type(exc).__name__}: {exc}")
        await asyncio.sleep(1.0)
        try:
            await asyncio.wait_for(self.sdk.connect(), timeout=self.RECONNECT_TIMEOUT)
            log("WeCom 长连接已重建")
        except Exception as exc:
            log(f"WeCom 长连接重建失败：{type(exc).__name__}: {exc}")

    def _note_send_failure(self) -> None:
        """进度发送失败时只安排一次后台重建，避免被进度任务收尾时取消。"""
        task = self._recover_task
        if task is not None and not task.done():
            return
        self._recover_task = asyncio.create_task(self._recover_connection())

    async def _close_stream(self, session: StreamSession) -> None:
        """stream id 到期前用一条 finish=True 的短消息收口，避免服务端直接作废。"""
        minutes = max(0.0, self._now() - session.opened_at) / 60
        try:
            await asyncio.wait_for(
                self.sdk.reply_stream(
                    session.frame,
                    session.stream_id,
                    f"…（已执行 {minutes:.0f} 分钟，任务仍在继续，下面换用新的消息继续输出）",
                    finish=True,
                ),
                timeout=10,
            )
        except Exception as exc:
            log(f"WeCom stream 收口失败（继续切换）：{type(exc).__name__}: {exc}")

    async def _rotate_if_due(self, session: StreamSession) -> bool:
        """距上次开流超过 STREAM_TTL 时收口旧 id 并换新 id。"""
        if self._now() - session.opened_at < self.STREAM_TTL:
            return False
        await self._close_stream(session)
        session.stream_id = generate_req_id("stream")
        session.opened_at = self._now()
        session.switches += 1
        log(f"[harness] WeCom stream 已切换第 {session.switches} 次，继续推送进度")
        return True

    def _progress(self, session: StreamSession, text: str) -> None:
        """非阻塞进度刷新：上一条未回执时只留最新文案，回执后立刻补发，不丢更新。"""
        session.pending_progress = wecom_truncate(text)
        task = session.progress_task
        if task is not None and not task.done():
            log("[harness] WeCom 进度已合并（上一条回执未完成）")
            return
        if self._now() - session.last_progress_at < self.PROGRESS_MIN_INTERVAL:
            return
        self._start_progress_send(session)

    def _start_progress_send(self, session: StreamSession) -> None:
        text, session.pending_progress = session.pending_progress, ""
        if not text:
            return
        session.last_progress_at = self._now()

        async def _send() -> None:
            try:
                await self._send_stream(session.frame, session.stream_id, text, finish=False)
            except TimeoutError:
                log(f"WeCom 进度发送超时（{self.SEND_TIMEOUT:.0f}s 内未回执）")
                self._note_send_failure()
                raise

        session.progress_task = asyncio.create_task(_send())
        session.progress_task.add_done_callback(lambda task: self._on_progress_done(task, session))

    def _on_progress_done(self, task: asyncio.Task, session: StreamSession) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log(f"WeCom 进度刷新失败：{type(exc).__name__}: {exc}")
        if session.pending_progress:
            self._start_progress_send(session)

    def _task_timed_out(self, started: float) -> bool:
        limit = float(getattr(self.cfg, "wecom_task_timeout", 0) or 0)
        return bool(limit) and self._now() - started >= limit

    async def _drain_progress(self, session: StreamSession) -> None:
        """收尾前把在途的进度发送等完，避免 finish=True 之后又冒出 finish=False。"""
        session.pending_progress = ""
        task = session.progress_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=5)
            except Exception:
                task.cancel()
        session.progress_task = None

    async def _run_with_refresh(self, session: StreamSession, task: str, progress: dict) -> str:
        def on_progress(event: dict[str, Any]) -> None:
            progress["event"] = event

        started = self._now()
        agent_task = asyncio.create_task(asyncio.to_thread(run_agent, task, self.cfg, self.client, on_progress))
        try:
            while True:
                done, _ = await asyncio.wait({agent_task}, timeout=self.STREAM_REFRESH_INTERVAL)
                if done:
                    try:
                        return str(agent_task.result())
                    except Exception as exc:
                        return f"任务执行异常：{type(exc).__name__}: {exc}"
                if self._task_timed_out(started):
                    agent_task.cancel()
                    return "任务超过最长执行时间，已终止。"
                await self._rotate_if_due(session)
                self._progress(session, format_progress(progress.get("event") or {}, started))
        except asyncio.CancelledError:
            agent_task.cancel()
            raise

    async def _on_text(self, frame) -> None:
        try:
            body = as_dict(frame.get("body"))
            msgid = str(body.get("msgid") or "")
            if msgid and msgid in self.seen:
                return
            if msgid:
                self.seen.append(msgid)
            text = wecom_text(body)
            session = StreamSession(frame, generate_req_id("stream"), self._now())
            if not text:
                await self._reply(frame, "目前只支持文本任务，请发送文字消息。", session.stream_id, True)
                return
            chat = str(body.get("chatid") or body.get("chattype") or "single")
            chattype = str(body.get("chattype") or "single")
            user = str(as_dict(body.get("from")).get("userid") or "unknown")
            if not wecom_allow_match(self.cfg.wecom_allow_from, user):
                log(f"WeCom 拒绝未授权用户：user={user}, msgid={msgid}")
                await self._reply(frame, "抱歉，您没有使用该机器人的权限。", session.stream_id, True)
                return
            task = (
                f"以下是企业微信 {chattype} 会话（{chat}）中用户 {user} 发来的任务，"
                f"请执行并把结果作为回复内容：\n\n{text}"
            )
            if not await self._reply(frame, "已收到任务，正在执行…", session.stream_id):
                return
            lock = self.chat_locks.setdefault(chat, asyncio.Lock())
            async with self.semaphore, lock:
                result = await self._run_with_refresh(session, task, {})
            await self._drain_progress(session)
            await self._rotate_if_due(session)
            if not await self._reply(frame, result, session.stream_id, True, retry=3):
                # 旧 stream 可能已被服务端作废：换一个新 id 再发一次，保证结果至少落在一个气泡里
                session.stream_id = generate_req_id("stream")
                if not await self._reply(frame, result, session.stream_id, True, retry=1):
                    log("WeCom 最终结果发送失败（换新 stream 后仍未送达），用户可能只看到执行中提示")
            log(f"WeCom 任务完成：chat={chat}, msgid={msgid}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"WeCom 回调异常：{type(exc).__name__}: {exc}")

    async def _on_enter(self, frame) -> None:
        try:
            name = self.cfg.wecom_bot_name or "vxbot"
            await self.sdk.reply_welcome(
                frame,
                {"msgtype": "text", "text": {"content": f"您好！我是{name}，请直接发送任务，我会执行后回复结果。"}},
            )
        except Exception as exc:
            log(f"WeCom 欢迎语失败：{type(exc).__name__}: {exc}")

    async def _on_kicked(self, frame) -> None:
        log("WeCom 收到 disconnected_event：另一个实例接管了本机器人，本实例停止重连")
        try:
            self.sdk.disconnect()
        except Exception as exc:
            log(f"WeCom 停止重连失败：{type(exc).__name__}: {exc}")

    async def _on_connected(self) -> None:
        log("WeCom WebSocket 已连接")

    async def _on_authenticated(self) -> None:
        log("WeCom 订阅认证成功")

    async def _on_disconnected(self, reason: str = "") -> None:
        log(f"WeCom 连接断开：{reason}")

    async def _on_reconnecting(self, attempt: int) -> None:
        log(f"WeCom 正在重连（第 {attempt} 次）")

    async def _on_error(self, error: Exception) -> None:
        log(f"WeCom 错误：{type(error).__name__}: {error}")


def read_task(argv: list[str]) -> str:
    if argv:
        return " ".join(argv).strip()
    if sys.stdin.isatty():
        return input("任务> ").strip()
    return sys.stdin.read().strip()


async def supervise(name: str, factory) -> None:
    """常驻任务失败后指数退避重启，一个 job 挂掉不会拖垮另一个。"""
    delay = 1
    while True:
        started = time.monotonic()
        try:
            await factory()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"{name} 异常退出：{type(exc).__name__}: {exc}")
        else:
            if time.monotonic() - started >= 60:
                delay = 1
        log(f"{name} 将在 {delay}s 后重启")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 60)


async def serve(cfg: Config, client: OpenAI) -> None:
    """运行企业微信长连接（异常自动重启）。"""
    if not (cfg.wecom_bot_id and cfg.wecom_secret):
        raise SystemExit("未配置 WECOM_AIBOT_ID / WECOM_AIBOT_SECRET，无法启动企业微信长连接")
    await supervise("WeCom 长连接", lambda: WeComBridge(cfg, client).run())


# ---------------------------------------------------------------------------
# CLI：config.json / init 向导 / serve
# ---------------------------------------------------------------------------

CONFIG_NAME = "config.json"
WECOM_QR_GENERATE_URL = "https://work.weixin.qq.com/ai/qc/generate"
WECOM_QR_POLL_URL = "https://work.weixin.qq.com/ai/qc/query_result"
WECOM_QR_TTL = 300
WECOM_QR_POLL_INTERVAL = 3
ADMIN_WAIT_TIMEOUT = 300
VERIFY_CODE_TIMEOUT = 300


def read_config_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"配置文件无法解析：{path}（{exc}）") from exc
    return as_dict(data)


def write_config_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def http_get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"企微接口请求失败：{exc}") from exc


def render_qr(url: str) -> str:
    qr = qrcode.QRCode(border=1)
    qr.add_data(url)
    qr.make(fit=True)
    buffer = io.StringIO()
    qr.print_ascii(out=buffer, invert=True)
    return buffer.getvalue()


def wecom_qr_start(source: str = "vxbot") -> tuple[str, str]:
    """向企微申请扫码会话，返回 (scode, 授权链接)。"""
    plat = {"win32": "2", "linux": "3"}.get(sys.platform, "1")
    body = http_get_json(f"{WECOM_QR_GENERATE_URL}?source={source}&plat={plat}")
    data = as_dict(body.get("data"))
    scode = str(data.get("scode") or "")
    auth_url = str(data.get("auth_url") or "")
    if not scode or not auth_url.startswith("https://work.weixin.qq.com/"):
        raise RuntimeError("企微扫码接口返回数据不完整，请重试")
    return scode, auth_url


def wecom_qr_poll(scode: str) -> dict:
    return as_dict(as_dict(http_get_json(f"{WECOM_QR_POLL_URL}?scode={scode}")).get("data"))


def wecom_scan_bind(timeout: int = WECOM_QR_TTL) -> tuple[str, str]:
    """扫码创建并绑定智能机器人，轮询直到拿到 bot_id / secret。"""
    scode, auth_url = wecom_qr_start()
    CONSOLE.print(
        Panel(render_qr(auth_url), title="[bold]企业微信扫码绑定[/]", subtitle="5 分钟内有效", border_style="cyan")
    )
    CONSOLE.print(f"若无法扫码，可在企业微信中打开：[link={auth_url}]{auth_url}[/link]")
    deadline = time.monotonic() + timeout
    with CONSOLE.status("等待扫码…"):
        while time.monotonic() < deadline:
            data = wecom_qr_poll(scode)
            status = str(data.get("status") or "").lower()
            if status == "success":
                info = as_dict(data.get("bot_info"))
                bot_id = str(info.get("botid") or "")
                secret = str(info.get("secret") or "")
                if not bot_id or not secret:
                    raise RuntimeError("企微返回的机器人凭据不完整，请重新运行 init")
                return bot_id, secret
            if status in ("expired", "timeout", "fail", "failed", "error"):
                raise RuntimeError(f"扫码绑定失败（{status}），请重新运行 init")
            time.sleep(WECOM_QR_POLL_INTERVAL)
    raise RuntimeError("扫码绑定超时（5 分钟），请重新运行 init")


def choose_model(models: list[str], raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ValueError("未选择模型")
    if raw.isdigit() and 1 <= int(raw) <= len(models):
        return models[int(raw) - 1]
    if raw in models:
        return raw
    raise ValueError(f"无效选择：{raw}")


def list_provider_models(api_key: str, base_url: str | None) -> list[str]:
    client = OpenAI(api_key=api_key, base_url=base_url or None)
    return sorted({m.id for m in client.models.list().data if getattr(m, "id", None)})


def _is_auth_error(exc: Exception) -> bool:
    """判断模型接口错误是否为认证失败（401/403 等），是则应重新输入 api_key。"""
    status = getattr(exc, "status_code", None)
    if status in (401, 403):
        return True
    name = type(exc).__name__
    return "Authentication" in name or "Permission" in name


def _ask_text(message: str, default: str = "", secret: bool = False, required: bool = False) -> str:
    """交互式文本输入（questionary）；不可用时回落内置 input/getpass，Ctrl+C 取消。"""
    while True:
        if sys.stdin.isatty():
            try:
                prompt = questionary.password(message) if secret else questionary.text(message, default=default)
                answer = prompt.ask()
            except KeyboardInterrupt:
                raise
            except Exception:
                answer = (
                    getpass.getpass(f"{message}（可按 Ctrl+C 取消）：")
                    if secret
                    else input(f"{message}（可按 Ctrl+C 取消）：")
                )
        else:
            answer = (
                getpass.getpass(f"{message}（可按 Ctrl+C 取消）：")
                if secret
                else input(f"{message}（可按 Ctrl+C 取消）：")
            )
        if answer is None:
            raise SystemExit("\n已取消")
        answer = str(answer).strip()
        if answer:
            return answer
        if default:
            return default
        if required:
            CONSOLE.print("[yellow]输入不能为空（可按 Ctrl+C 取消）[/]")
            continue
        return ""


async def _ask_text_async(message: str, default: str = "", required: bool = False) -> str:
    """异步版文本输入（长连接会话内提问），语义同 _ask_text。"""
    while True:
        if sys.stdin.isatty():
            try:
                answer = await questionary.text(message, default=default).ask_async()
            except KeyboardInterrupt:
                raise
            except Exception:
                answer = await asyncio.to_thread(input, f"{message}（可按 Ctrl+C 取消）：")
        else:
            answer = await asyncio.to_thread(input, f"{message}（可按 Ctrl+C 取消）：")
        if answer is None:
            raise SystemExit("\n已取消")
        answer = str(answer).strip()
        if answer:
            return answer
        if default:
            return default
        if required:
            CONSOLE.print("[yellow]输入不能为空（可按 Ctrl+C 取消）[/]")
            continue
        return ""


def _ask_select(message: str, choices: list[str]) -> str:
    """交互式选择（questionary）；不可用时回落编号/名称输入。"""
    if sys.stdin.isatty():
        try:
            answer = questionary.select(message, choices=choices).ask()
            if answer is None:
                raise SystemExit("\n已取消")
            return answer
        except KeyboardInterrupt:
            raise
        except SystemExit:
            raise
        except Exception:
            pass
    table = Table(title=message)
    table.add_column("#", justify="right", style="cyan")
    table.add_column("模型", style="green")
    for index, name in enumerate(choices, 1):
        table.add_row(str(index), name)
    CONSOLE.print(table)
    while True:
        try:
            return choose_model(choices, input("选择模型（输入编号或模型名，可按 Ctrl+C 取消）："))
        except ValueError as exc:
            CONSOLE.print(f"[yellow]{exc}，请重新选择[/]")


def select_model_interactive(api_key: str, base_url: str | None) -> tuple[str, str]:
    """拉取可用模型供选择，返回 (api_key, model)；认证失败时提示重新输入 api_key。"""
    while True:
        try:
            models = list_provider_models(api_key, base_url)
        except Exception as exc:
            if _is_auth_error(exc):
                CONSOLE.print(f"[red]认证失败：[/]{exc}")
                api_key = _ask_text("api_key 不正确，请重新输入（输入不回显）：", secret=True, required=True)
                continue
            log(f"获取模型列表失败：{type(exc).__name__}: {exc}")
            model = _ask_text("无法获取模型列表，请直接输入模型名：", required=True)
            return api_key, model
        if not models:
            model = _ask_text("接口未返回模型列表，请直接输入模型名：", required=True)
            return api_key, model
        model = _ask_select("选择模型：", models)
        return api_key, choose_model(models, model)


def prompt_provider() -> dict:
    provider_name = _ask_text("provider_name：", required=True)
    base_url = _ask_text("base_url（OpenAI 兼容接口，如 https://api.openai.com/v1，可留空用官方）：")
    api_key = _ask_text("api_key（输入不回显）：", secret=True, required=True)
    api_key, model = select_model_interactive(api_key, base_url or None)
    return {"provider_name": provider_name, "base_url": base_url, "api_key": api_key, "model": model}


async def _wait_admin(events: asyncio.Queue, timeout: float) -> tuple[str, str]:
    """等待第一个用户消息/入会话事件，返回 (userid, 发送目标)。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("等待管理员消息超时（5 分钟），请重新运行 init")
        _, body = await asyncio.wait_for(events.get(), timeout=remaining)
        user = str(as_dict(body.get("from")).get("userid") or "")
        if not user:
            continue
        return user, str(body.get("chatid") or "") or user


async def _safe_send(client: WSClient, target: str, content: str) -> bool:
    """主动发送企微消息（markdown）；回执失败只记日志，不中断 init 流程。"""
    try:
        await client.send_message(target, {"msgtype": "markdown", "markdown": {"content": content}})
        return True
    except Exception as exc:
        log(f"企微消息发送失败（不影响流程）：{type(exc).__name__}: {exc}")
        return False


async def _ensure_connected(client: WSClient) -> None:
    """建立企微长连接并确认握手成功；失败给出可操作的错误提示。"""
    try:
        await client.connect()
    except Exception as exc:
        raise RuntimeError(f"连接企业微信长连接失败：{type(exc).__name__}: {exc}，请检查网络或代理后重试") from exc
    if not client.is_connected:
        raise RuntimeError("连接企业微信长连接失败（多次重试后仍未连上），请检查网络或代理后重试")


async def _wait_code(client: WSClient, events: asyncio.Queue, code: str, target: str, timeout: float) -> None:
    """等待用户在企微回复与终端一致的验证码。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("验证码确认超时（5 分钟），请重新运行 init")
        kind, body = await asyncio.wait_for(events.get(), timeout=remaining)
        if kind != "text":
            continue
        text = wecom_text(body)
        if not text:
            continue
        if text.strip().upper() == code:
            return
        await _safe_send(client, target, "验证码不正确，请重新输入。")


async def wecom_setup_session(bot_id: str, secret: str, default_name: str = "vxbot") -> dict:
    """连接企业微信完成管理员验证、授权范围与机器人命名，返回 admin/allow/name 信息。"""
    client = WSClient(WSClientOptions(bot_id=bot_id, secret=secret))
    events: asyncio.Queue = asyncio.Queue()

    def on_text(frame) -> None:
        events.put_nowait(("text", as_dict(frame.get("body"))))

    def on_enter(frame) -> None:
        events.put_nowait(("enter", as_dict(frame.get("body"))))

    def on_error(exc) -> None:
        # 必须注册 error 监听：SDK 的 emit("error") 在无监听时会把异常直接抛出，导致 init 退出
        log(f"企微连接错误（SDK 自动重连）：{type(exc).__name__}: {exc}")

    client.on("message.text", on_text)
    client.on("event.enter_chat", on_enter)
    client.on("error", on_error)
    try:
        await _ensure_connected(client)
        CONSOLE.print("[green]已连接企业微信[/]。请在企业微信中找到该机器人进入会话（发送任意消息可更快完成识别）…")
        admin_userid, target = await _wait_admin(events, ADMIN_WAIT_TIMEOUT)
        CONSOLE.print(f"识别到管理员用户：[bold]{admin_userid}[/]")
        code = secrets.token_hex(3).upper()
        CONSOLE.print(
            Panel(
                f"[bold yellow]{code}[/]",
                title="管理员验证码",
                subtitle="请在企业微信中回复此验证码",
                border_style="yellow",
            )
        )
        await _safe_send(client, target, "请回复验证码以完成管理员绑定（验证码显示在运行 init 的终端上）")
        await _wait_code(client, events, code, target, VERIFY_CODE_TIMEOUT)
        CONSOLE.print("[green]管理员验证通过[/]。")
        bot_name = await _ask_text_async(f"机器人名称（回车默认 {default_name}）：", default=default_name)
        allow_from = await _ask_text_async("允许使用机器人的 userid（逗号分隔；* 允许所有人）：", default=admin_userid)
        await _safe_send(client, target, f"欢迎使用 {bot_name}！配置已完成，直接发送任务即可。")
        return {"admin_userid": admin_userid, "allow_from": allow_from, "bot_name": bot_name}
    finally:
        client.disconnect()


def config_from_config_json(data: dict, workspace: Path) -> Config:
    provider = as_dict(data.get("provider"))
    wecom = as_dict(data.get("wecom"))
    agent = as_dict(data.get("agent"))
    missing = []
    if not provider.get("api_key"):
        missing.append("provider.api_key")
    if not provider.get("model"):
        missing.append("provider.model")
    if not wecom.get("bot_id"):
        missing.append("wecom.bot_id")
    if not wecom.get("secret"):
        missing.append("wecom.secret")
    if missing:
        raise SystemExit("配置文件缺少：" + "、".join(missing) + "，请先运行 vxbot init")

    def section_int(section: dict, key: str, env_name: str, default: int) -> int:
        value = section.get(key)
        if value is None or str(value).strip() == "":
            return env_int(env_name, default)
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise SystemExit(f"{key} 必须是整数") from exc

    temperature_raw = agent.get("temperature")
    try:
        if temperature_raw is not None and str(temperature_raw).strip() != "":
            temperature = float(temperature_raw)
        else:
            temperature = float(os.environ.get("OPENAI_TEMPERATURE") or "0")
    except ValueError as exc:
        raise SystemExit("temperature 必须是数字") from exc

    return Config(
        api_key=str(provider.get("api_key")),
        base_url=str(provider.get("base_url") or "").strip() or None,
        model=str(provider.get("model")),
        temperature=temperature,
        max_steps=section_int(agent, "max_steps", "AGENT_MAX_STEPS", 20),
        bash_timeout=section_int(agent, "bash_timeout", "BASH_TIMEOUT", 60),
        output_limit=section_int(agent, "output_limit", "AGENT_OUTPUT_LIMIT", 8000),
        workdir=str(workspace),
        state_dir=Path(str(agent.get("state_dir") or os.environ.get("AGENT_STATE_DIR") or (workspace / ".vxbot"))),
        wecom_bot_id=str(wecom.get("bot_id")),
        wecom_secret=str(wecom.get("secret")),
        wecom_ws_url=(
            str(wecom.get("ws_url") or os.environ.get("WECOM_WS_URL") or "wss://openws.work.weixin.qq.com")
        ).strip()
        or "wss://openws.work.weixin.qq.com",
        wecom_heartbeat=section_int(wecom, "heartbeat", "WECOM_HEARTBEAT_INTERVAL", 30),
        wecom_reconnect_delay=section_int(wecom, "reconnect_delay", "WECOM_RECONNECT_DELAY", 5),
        wecom_max_concurrency=section_int(wecom, "max_concurrency", "WECOM_MAX_CONCURRENCY", 2),
        wecom_bot_name=str(wecom.get("bot_name") or "vxbot"),
        wecom_allow_from=str(wecom.get("allow_from") or os.environ.get("WECOM_ALLOW_FROM") or "*"),
        wecom_task_timeout=section_int(wecom, "task_timeout", "WECOM_TASK_TIMEOUT", 0),
    )


def cmd_init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="vxbot init",
        description="初始化 workspace：绑定大模型提供商与企业微信，验证管理员并配置机器人名称",
    )
    parser.add_argument("workspace", nargs="?", default=".", help="workspace 目录（默认当前目录）")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        raise SystemExit("init 需要在交互式终端中运行")
    workspace = Path(args.workspace).expanduser().resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    config_path = workspace / CONFIG_NAME
    config = read_config_json(config_path)
    CONSOLE.rule("[bold]vxbot init[/]")
    if not config_path.exists():
        CONSOLE.print(f"未找到 {config_path}，将创建新的配置文件。")

    provider = as_dict(config.get("provider"))
    if provider.get("provider_name") and provider.get("base_url") and provider.get("api_key"):
        CONSOLE.print(f"[green]✓[/] 大模型提供商已绑定：{provider.get('provider_name')}")
        if not provider.get("model"):
            provider["api_key"], provider["model"] = select_model_interactive(
                str(provider.get("api_key")), str(provider.get("base_url") or "") or None
            )
            config["provider"] = provider
            write_config_json(config_path, config)
    else:
        CONSOLE.print("大模型提供商未绑定，请输入：")
        provider = prompt_provider()
        config["provider"] = provider
        write_config_json(config_path, config)
    CONSOLE.print(f"[green]✓[/] 已绑定提供商 {provider['provider_name']}，模型：[bold]{provider['model']}[/]")

    wecom = as_dict(config.get("wecom"))
    if wecom.get("bot_id") and wecom.get("secret"):
        CONSOLE.print(f"[green]✓[/] 企业微信已绑定：{wecom.get('bot_id')}")
    else:
        CONSOLE.print("企业微信未绑定，开始扫码绑定…")
        bot_id, secret = wecom_scan_bind()
        wecom["bot_id"] = bot_id
        wecom["secret"] = secret
        config["wecom"] = wecom
        write_config_json(config_path, config)
        CONSOLE.print(f"[green]✓[/] 绑定成功：bot_id={bot_id}")

    try:
        info = asyncio.run(wecom_setup_session(str(wecom.get("bot_id")), str(wecom.get("secret"))))
    except (RuntimeError, OSError) as exc:
        raise SystemExit(str(exc)) from exc
    wecom.update(info)
    wecom.pop("admin_chatid", None)  # 旧字段已由 allow_from 取代
    config["wecom"] = wecom
    write_config_json(config_path, config)
    CONSOLE.print(
        Panel(f"配置完成，已写入 {config_path}\n允许使用的用户：[bold]{info['allow_from']}[/]", border_style="green")
    )
    return 0


def _force_exit(code: int) -> None:
    """跳过线程池 / atexit 等待直接退出（Ctrl+C 兜底）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


def _run_service(coro) -> None:
    """运行服务协程；Ctrl+C 时先取消任务做清理，然后立即强制退出。

    asyncio.run 关闭时会等待线程池收尾（最长 300 秒）并触发异步生成器关闭噪音，
    故不用 asyncio.run，改为自管事件循环 + 取消任务后直接退出。
    非 Ctrl+C 的异常必须打出来：否则进程会静默 0 退出，只剩「卡死」现象。
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(coro)
    code = 0
    try:
        loop.run_until_complete(task)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，正在停止…")
    except BaseException as exc:  # noqa: BLE001 - 退出路径要把真实原因打出来
        code = 1
        log(f"服务异常退出：{type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        if not task.done():
            task.cancel()
        try:
            loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
        except BaseException:
            pass  # 清理阶段再次 Ctrl+C 也直接退出
        loop.close()
        log("已手动停止" if code == 0 else "服务已退出（异常）")
        _force_exit(code)


def cmd_serve(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="vxbot serve",
        description="按配置文件与 workspace 运行企业微信长连接服务",
    )
    parser.add_argument("--workspace", default=".", help="workspace 目录（默认当前目录）")
    parser.add_argument("--config", default=None, help="配置文件路径（默认 <workspace>/config.json）")
    args = parser.parse_args(argv)
    workspace = Path(args.workspace).expanduser().resolve()
    config_path = Path(args.config).expanduser().resolve() if args.config else workspace / CONFIG_NAME
    data = read_config_json(config_path)
    if not data:
        raise SystemExit(f"配置文件不存在或为空：{config_path}，请先运行 vxbot init")
    cfg = config_from_config_json(data, workspace)
    client = create_client(cfg)
    log(f"serve 启动：config={config_path}, workspace={workspace}")
    _run_service(serve(cfg, client))
    return 0


USAGE = """vxbot：OpenAI 兼容接口 + bash 工具 + 企业微信智能机器人长连接

用法：
  vxbot init [WORKSPACE]              交互式初始化：绑定大模型提供商与企业微信，写入 config.json
  vxbot serve [--workspace DIR] [--config PATH]
                                     按 config.json 运行企业微信长连接服务
  vxbot --once "任务"                 用环境变量配置一次性执行任务
  vxbot                               常驻模式（环境变量配置，等价于 serve 的环境变量模式）
  vxbot --help                        显示本帮助

子命令之外的模式从环境变量读取配置（OPENAI_API_KEY 等），见 README「环境变量」。"""


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return
    if argv and argv[0] == "init":
        try:
            raise SystemExit(cmd_init(argv[1:]))
        except KeyboardInterrupt:
            raise SystemExit("\n已取消")
    if argv and argv[0] == "serve":
        raise SystemExit(cmd_serve(argv[1:]))
    cfg = load_config()
    argv = sys.argv[1:]
    once = "--once" in argv
    argv = [arg for arg in argv if arg != "--once"]
    if once:
        task = read_task(argv)
        if not task:
            raise SystemExit("请提供任务：python vxbot.py --once '任务描述'")
        print(run_agent(task, cfg))
        return
    if argv:
        raise SystemExit("常驻模式不接受任务参数；一次性任务请用 --once '任务描述'")

    client = create_client(cfg)
    try:
        _run_service(serve(cfg, client))
    except KeyboardInterrupt:
        log("已手动停止")


if __name__ == "__main__":
    main()
