"""bot0：单文件 ReAct Agent（OpenAI 兼容接口 + bash 工具 + GOAL.md 目标守护）。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from openai import OpenAI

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


def read_task(argv: list[str]) -> str:
    if argv:
        return " ".join(argv).strip()
    if sys.stdin.isatty():
        return input("任务> ").strip()
    return sys.stdin.read().strip()


def main() -> None:
    cfg = load_config()
    argv = sys.argv[1:]
    once = "--once" in argv
    argv = [arg for arg in argv if arg != "--once"]
    if once:
        task = read_task(argv)
        if not task:
            raise SystemExit("请提供任务：python bot0.py --once '任务描述'")
        print(run_agent(task, cfg))
        return

    task = read_task(argv) if argv else None
    client = create_client(cfg)
    try:
        monitor_loop(task, cfg, client)
    except KeyboardInterrupt:
        log("已手动停止")


if __name__ == "__main__":
    main()
