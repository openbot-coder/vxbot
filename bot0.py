"""bot0：单文件 ReAct Agent（OpenAI 兼容接口 + bash 工具 + GOAL.md 目标守护）。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI
import websockets
from websockets.asyncio.client import ClientConnection

SYSTEM_PROMPT = """你是一个编码 Agent，运行在 Docker 容器内的最小框架中。
框架只做一件事：把当前对话发给你，执行你调用的 bash 命令，并把输出作为 Observation 追加到对话里。其余都不替你决定：如何拆解任务、如何使用上下文、如何安排步骤，全部由你自己管理。以最高的效率和准确度完成任务，尽力做到最好。

可用工具：bash —— 在容器当前工作目录执行 shell 命令。

严格按下面的 ReAct 格式回复：每轮只输出一段 Thought 和一个 Action（或 Final Answer），格式之外不要写任何文字，命令不要包在代码块里，也不要输出 `</parameter>` 之类的标签：

Thought: <当前判断与下一步计划>
Action: bash
Action Input: <要执行的 shell 命令>

命令和输出都要精简（例如用 head、grep、tail 截取）：每条 Observation 都会追加到对话中并一直占用上下文。收到 Observation 后继续下一步。

任务完成时不要输出 Action。这条回复结束当前任务；随后框架会按 GOAL.md 核验结果，如果目标未达成，会把核验反馈发回给你继续。完成时说明产出了什么、放在哪里：

Thought: <简要总结>
Final Answer: <产出内容与位置>"""

VERIFY_PROMPT = """你是目标核验器。根据给定目标和 Agent 的执行结果，判断目标是否已经达成。
第一行必须严格输出 ACHIEVED: yes 或 ACHIEVED: no，后面可以跟一句理由。不要输出其他格式。"""

MARKERS = re.compile(r"^\s*(Thought|Action|Action Input|Final Answer):", re.M)
ACHIEVED_RE = re.compile(r"(?im)^\s*ACHIEVED:\s*(yes|no)\b")
TOOL_CALL_RE = re.compile(
    r"<parameter(?:\s+name)?\s*=?\s*[\"']?command[\"']?\s*>(.*?)</parameter\s*>", re.S | re.I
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
    goal_file: Path
    check_interval: int
    wecom_bot_id: str
    wecom_secret: str
    wecom_ws_url: str
    wecom_token_cache: Path
    wecom_heartbeat: int
    wecom_reconnect_delay: int


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise SystemExit(f"{name} 必须是整数") from exc


def load_config() -> Config:
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("缺少环境变量 OPENAI_API_KEY")
    try:
        temperature = float(os.environ.get("OPENAI_TEMPERATURE", "0"))
    except ValueError as exc:
        raise SystemExit("OPENAI_TEMPERATURE 必须是数字") from exc
    return Config(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        temperature=temperature,
        max_steps=env_int("AGENT_MAX_STEPS", 20),
        bash_timeout=env_int("BASH_TIMEOUT", 60),
        output_limit=env_int("AGENT_OUTPUT_LIMIT", 8000),
        workdir=os.environ.get("BASH_WORKDIR") or os.getcwd(),
        goal_file=Path(__file__).resolve().parent / "GOAL.md",
        check_interval=env_int("GOAL_CHECK_INTERVAL", 60),
        wecom_bot_id=os.environ.get("WECOM_AIBOT_ID", "").strip(),
        wecom_secret=os.environ.get("WECOM_AIBOT_SECRET", "").strip(),
        wecom_ws_url=os.environ.get("WECOM_WS_URL", "wss://openws.work.weixin.qq.com").strip(),
        wecom_token_cache=Path(
            os.environ.get("WECOM_TOKEN_CACHE") or str(Path(__file__).resolve().parent / ".wecom_token.json")
        ),
        wecom_heartbeat=env_int("WECOM_HEARTBEAT_INTERVAL", 30),
        wecom_reconnect_delay=env_int("WECOM_RECONNECT_DELAY", 5),
    )


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def section(text: str, name: str) -> str | None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith(name + ":"):
            continue
        value = stripped[len(name) + 1 :].strip()
        for following in lines[index + 1 :]:
            if MARKERS.match(following):
                break
            value += "\n" + following
        return value.strip()
    return None


def clean_command(value: str) -> str:
    value = value.strip()
    if value.startswith("```"):
        value = re.sub(r"^```[a-zA-Z]*\n?", "", value)
        value = re.sub(r"\n?```$", "", value).strip()
    # 部分模型会把工具调用标签混进 Action Input，例如结尾的 </parameter> / </invoke>
    value = re.sub(
        r"(?i)</?(?:parameter(?:\s+name)?(?:\s*=?\s*[\"']?command[\"']?)?"
        r"|function(?:=[^>\s]+)?|tool_call|tool|invoke|action|command|bash)\s*>",
        "",
        value,
    )
    return value.strip()


def parse_react(text: str) -> tuple[str, str | tuple[str, str]]:
    final = section(text, "Final Answer")
    if final is not None:
        return "final", final
    calls = [clean_command(call) for call in TOOL_CALL_RE.findall(text)]
    if calls:
        return "action", ("bash", "\n".join(call for call in calls if call))
    action = section(text, "Action")
    command = section(text, "Action Input")
    if action and command:
        return "action", (action, clean_command(command))
    return "invalid", text


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... [输出已截断 {len(text) - limit} 字符] ...\n{text[-half:]}"


def run_bash(command: str, cfg: Config) -> str:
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
    return truncate(output, cfg.output_limit)


def create_client(cfg: Config) -> OpenAI:
    return OpenAI(api_key=cfg.api_key, base_url=cfg.base_url, timeout=120.0, max_retries=2)


def call_llm(client: OpenAI, cfg: Config, messages: list[dict[str, str]]) -> str:
    response = client.chat.completions.create(
        model=cfg.model,
        messages=messages,
        temperature=cfg.temperature,
    )
    return response.choices[0].message.content or ""


def normalize_assistant(content: str, kind: str, payload) -> str:
    """写回对话的内容统一成 ReAct 格式，避免模型被自己夹带的工具标签带偏。"""
    if kind == "final":
        return f"Thought: 任务完成。\nFinal Answer: {payload}"
    if kind == "action":
        tool, command = payload  # type: ignore[misc]
        thought = section(content, "Thought") or "继续执行下一步。"
        return f"Thought: {thought}\nAction: {tool}\nAction Input: {command}"
    return content


def run_agent(task: str, cfg: Config, client: OpenAI | None = None) -> str:
    client = client or create_client(cfg)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task},
    ]
    for step in range(1, cfg.max_steps + 1):
        content = call_llm(client, cfg, messages)
        log(f"\n=== Step {step} ===\n{content}")
        kind, payload = parse_react(content)
        messages.append(
            {"role": "assistant", "content": normalize_assistant(content, kind, payload)}
        )

        if kind == "final":
            return str(payload)
        if kind == "action":
            tool, command = payload  # type: ignore[misc]
            observation = (
                run_bash(command, cfg)
                if tool == "bash"
                else f"未知工具 {tool!r}，可用工具只有 bash。"
            )
        else:
            observation = "格式错误：请只输出 Thought/Action/Action Input 或 Final Answer。"
        log(f"--- Observation ---\n{observation}")
        messages.append({"role": "user", "content": f"Observation: {observation}"})
    return f"已达最大步数 {cfg.max_steps}，任务未完成。"


def read_goal(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def verify_goal(client: OpenAI, cfg: Config, goal: str, result: str) -> tuple[bool, str]:
    messages = [
        {"role": "system", "content": VERIFY_PROMPT},
        {"role": "user", "content": f"目标：\n{goal}\n\nAgent 执行结果：\n{result}"},
    ]
    reply = call_llm(client, cfg, messages).strip()
    match = ACHIEVED_RE.search(reply)
    achieved = bool(match and match.group(1).lower() == "yes")
    return achieved, reply


def monitor_loop(task: str | None, cfg: Config, client: OpenAI) -> None:
    feedback = ""
    while True:
        goal = read_goal(cfg.goal_file)
        if not goal:
            log(f"GOAL.md 为空或不存在：{cfg.goal_file}；{cfg.check_interval}s 后重试")
            time.sleep(cfg.check_interval)
            continue

        current = goal if task is None else task
        task = None
        if feedback:
            current = f"{current}\n\n上一轮核验反馈：{feedback}"

        result = run_agent(current, cfg, client)
        print(result, flush=True)

        achieved, reason = verify_goal(client, cfg, goal, result)
        if not achieved:
            log(f"目标未达成：{reason}；继续尝试")
            feedback = reason
            continue

        log(f"目标已达成：{reason}")
        done_goal = goal
        while True:
            time.sleep(cfg.check_interval)
            latest = read_goal(cfg.goal_file)
            if not latest:
                log("GOAL.md 暂不可读，继续等待")
                continue
            if latest != done_goal:
                log("检测到新目标，开始执行")
                feedback = ""
                break
            log(f"目标未变化，{cfg.check_interval}s 后继续检查")



# ---------------------------------------------------------------------------
# 企业微信智能机器人：长连接（WebSocket）接入 + OpenAPI Token 缓存
# ---------------------------------------------------------------------------

TOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/aibot/get_token"
TOKEN_REFRESH_MARGIN = 300  # 提前 5 分钟刷新，避免边界过期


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
            tmp = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "bot_id": self.bot_id,
                        "access_token": token,
                        "expires_at": self._expires_at,
                    }
                ),
                encoding="utf-8",
            )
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
        signature = hashlib.sha256(
            f"{self.secret}{self.bot_id}{now}{nonce}".encode("utf-8")
        ).hexdigest()
        payload = json.dumps(
            {
                "bot_id": self.bot_id,
                "time": now,
                "nonce": nonce,
                "signature": signature,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            TOKEN_URL,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise RuntimeError(f"WeCom token 请求失败：{exc}") from exc
        if data.get("errcode") != 0 or not data.get("access_token"):
            raise RuntimeError(
                f"WeCom token 获取失败：errcode={data.get('errcode')}, errmsg={data.get('errmsg')}"
            )
        self._save_cache(str(data["access_token"]), int(data.get("expires_in", 86400)))
        return self._token

    async def get(self, force: bool = False) -> str:
        async with self._lock:
            if not force and self._token and time.time() < self._expires_at:
                return self._token
            return await asyncio.to_thread(self._fetch)


def wecom_req_id(prefix: str = "req") -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(6)}"


def wecom_text(body: dict) -> str:
    """从消息回调 body 中提取用户文本（text / mixed / voice）。"""
    msgtype = body.get("msgtype", "")
    if msgtype == "text":
        return str(body.get("text", {}).get("content", "")).strip()
    if msgtype == "voice":
        return str(body.get("voice", {}).get("content", "")).strip()
    if msgtype == "mixed":
        parts = []
        for item in body.get("mixed", {}).get("msg_item", []):
            if item.get("msgtype") == "text":
                parts.append(str(item.get("text", {}).get("content", "")))
        return " ".join(parts).strip()
    return ""


def wecom_truncate(text: str, limit: int = 20000) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[:limit].decode("utf-8", "ignore") + "\n... [回复已截断]"


class WeComBot:
    """企业微信长连接客户端：订阅、心跳、断线重连、消息回调与回复。"""

    def __init__(self, cfg: Config, client: OpenAI):
        self.cfg = cfg
        self.client = client
        self.tokens = WeComTokenManager(cfg.wecom_bot_id, cfg.wecom_secret, cfg.wecom_token_cache)
        self.ws: ClientConnection | None = None
        self.send_lock = asyncio.Lock()
        self.seen: deque[str] = deque(maxlen=2000)
        self.pending: set[asyncio.Task] = set()

    async def send(self, payload: dict) -> bool:
        if self.ws is None:
            return False
        try:
            async with self.send_lock:
                await self.ws.send(json.dumps(payload, ensure_ascii=False))
            return True
        except Exception as exc:
            log(f"WeCom 发送失败：{type(exc).__name__}: {exc}")
            return False

    async def reply(self, req_id: str, content: str, finish: bool, stream_id: str) -> None:
        await self.send(
            {
                "cmd": "aibot_respond_msg",
                "headers": {"req_id": req_id},
                "body": {
                    "msgtype": "stream",
                    "stream": {
                        "id": stream_id,
                        "finish": finish,
                        "content": wecom_truncate(content or "任务已结束，但没有输出。"),
                    },
                },
            }
        )

    async def welcome(self, req_id: str) -> None:
        await self.send(
            {
                "cmd": "aibot_respond_welcome_msg",
                "headers": {"req_id": req_id},
                "body": {
                    "msgtype": "text",
                    "text": {"content": "您好！我是 bot0，请直接发送任务，我会执行后回复结果。"},
                },
            }
        )

    async def handle_message(self, req_id: str, body: dict) -> None:
        msgid = str(body.get("msgid", ""))
        if msgid and msgid in self.seen:
            return
        if msgid:
            self.seen.append(msgid)
        text = wecom_text(body)
        if not text:
            await self.reply(req_id, "目前只支持文本任务，请发送文字消息。", True, wecom_req_id("stream"))
            return
        chat = body.get("chatid") or body.get("chattype", "single")
        user = body.get("from", {}).get("userid", "unknown")
        task = (
            f"以下是企业微信 {body.get('chattype', 'single')} 会话（{chat}）中用户 {user} 发来的任务，"
            f"请执行并把结果作为回复内容：\n\n{text}"
        )
        stream_id = wecom_req_id("stream")
        await self.reply(req_id, "已收到任务，正在执行…", False, stream_id)
        try:
            result = await asyncio.to_thread(run_agent, task, self.cfg, self.client)
        except Exception as exc:
            result = f"任务执行异常：{type(exc).__name__}: {exc}"
            log(f"WeCom 任务异常：{exc}")
        await self.reply(req_id, result, True, stream_id)
        log(f"WeCom 任务完成：chat={chat}, msgid={msgid}")

    async def handle_event(self, req_id: str, body: dict) -> None:
        event = body.get("event", {}).get("eventtype", "")
        if event == "enter_chat":
            await self.welcome(req_id)

    async def heartbeat(self) -> None:
        while True:
            await asyncio.sleep(max(5, self.cfg.wecom_heartbeat))
            if self.ws is None:
                continue
            await self.send({"cmd": "ping", "headers": {"req_id": wecom_req_id("ping")}})

    async def run(self) -> None:
        # 启动时预热 token 缓存（失败不阻断长连接）
        try:
            await self.tokens.get()
            log("WeCom token 已就绪（缓存或新获取）")
        except Exception as exc:
            log(f"WeCom token 预热失败，稍后重试：{exc}")
        delay = self.cfg.wecom_reconnect_delay
        heartbeat_task: asyncio.Task | None = None
        while True:
            try:
                async with websockets.connect(
                    self.cfg.wecom_ws_url,
                    ping_interval=None,
                    open_timeout=15,
                    max_size=2**22,
                ) as ws:
                    self.ws = ws
                    if heartbeat_task is None:
                        heartbeat_task = asyncio.create_task(self.heartbeat())
                    req_id = wecom_req_id("sub")
                    self._subscribe_req_id = req_id
                    await ws.send(
                        json.dumps(
                            {
                                "cmd": "aibot_subscribe",
                                "headers": {"req_id": req_id},
                                "body": {
                                    "bot_id": self.cfg.wecom_bot_id,
                                    "secret": self.cfg.wecom_secret,
                                },
                            }
                        )
                    )
                    log(f"WeCom 长连接已建立，订阅请求已发送：{self.cfg.wecom_ws_url}")
                    delay = self.cfg.wecom_reconnect_delay
                    async for raw in ws:
                        try:
                            msg = json.loads(raw)
                        except (ValueError, TypeError):
                            log(f"WeCom 收到非 JSON 消息：{str(raw)[:200]}")
                            continue
                        cmd = msg.get("cmd", "")
                        headers = msg.get("headers", {}) or {}
                        rid = str(headers.get("req_id", ""))
                        if cmd == "aibot_msg_callback":
                            task = asyncio.create_task(self.handle_message(rid, msg.get("body", {})))
                            self.pending.add(task)
                            task.add_done_callback(self.pending.discard)
                        elif cmd == "aibot_event_callback":
                            task = asyncio.create_task(self.handle_event(rid, msg.get("body", {})))
                            self.pending.add(task)
                            task.add_done_callback(self.pending.discard)
                        elif cmd in ("ping", "pong") or "errcode" in msg:
                            if msg.get("errcode") not in (None, 0):
                                log(f"WeCom 响应错误：cmd={cmd}, errcode={msg.get('errcode')}, errmsg={msg.get('errmsg')}")
                            elif rid == getattr(self, "_subscribe_req_id", ""):
                                log("WeCom 订阅成功，开始接收消息回调")
                        else:
                            log(f"WeCom 忽略消息：cmd={cmd}")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"WeCom 连接异常：{type(exc).__name__}: {exc}")
            finally:
                self.ws = None
            log(f"WeCom 连接断开，{delay}s 后重连")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)



def read_task(argv: list[str]) -> str:
    if argv:
        return " ".join(argv).strip()
    if sys.stdin.isatty():
        return input("任务> ").strip()
    return sys.stdin.read().strip()


async def serve(cfg: Config, client: OpenAI, task: str | None, wecom_only: bool) -> None:
    """并行运行 GOAL 守护与企业微信长连接。"""
    jobs: list[asyncio.Task] = []
    if not wecom_only:
        jobs.append(asyncio.create_task(asyncio.to_thread(monitor_loop, task, cfg, client)))
    if cfg.wecom_bot_id and cfg.wecom_secret:
        jobs.append(asyncio.create_task(WeComBot(cfg, client).run()))
    else:
        log("未配置 WECOM_AIBOT_ID / WECOM_AIBOT_SECRET，仅运行 GOAL 守护")
    if not jobs:
        raise SystemExit("没有可运行的服务")
    await asyncio.gather(*jobs)


def main() -> None:
    cfg = load_config()
    argv = sys.argv[1:]
    once = "--once" in argv
    wecom_only = "--wecom-only" in argv
    no_wecom = "--no-wecom" in argv
    argv = [arg for arg in argv if arg not in ("--once", "--wecom-only", "--no-wecom")]
    if once:
        task = read_task(argv)
        if not task:
            raise SystemExit("请提供任务：python bot0.py --once '任务描述'")
        print(run_agent(task, cfg))
        return

    task = read_task(argv) if argv else None
    client = create_client(cfg)
    try:
        if no_wecom:
            monitor_loop(task, cfg, client)
        else:
            asyncio.run(serve(cfg, client, task, wecom_only))
    except KeyboardInterrupt:
        log("已手动停止")


if __name__ == "__main__":
    main()
