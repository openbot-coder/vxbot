"""配置：环境变量与 config.json 两套来源，产出统一的 Config。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from .util import as_dict

CONFIG_NAME = "config.json"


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
    agent_shell: str


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or str(default))
    except ValueError as exc:  # pragma: no cover - 非整数环境变量，运行期配置错误
        raise SystemExit(f"{name} 必须是整数") from exc


def load_config() -> Config:
    """环境变量模式：Docker/一次性任务用。"""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("缺少环境变量 OPENAI_API_KEY")
    try:
        temperature = float(os.environ.get("OPENAI_TEMPERATURE") or "0")
    except ValueError as exc:  # pragma: no cover - 非数字温度，运行期配置错误
        raise SystemExit("OPENAI_TEMPERATURE 必须是数字") from exc
    return Config(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=os.environ.get("OPENAI_MODEL") or "gpt-4o-mini",
        temperature=temperature,
        max_steps=env_int("AGENT_MAX_STEPS", 1000),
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
        agent_shell=os.environ.get("AGENT_SHELL") or "auto",
    )


def read_config_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:  # pragma: no cover - 配置损坏防御
        raise SystemExit(f"配置文件无法解析：{path}（{exc}）") from exc
    return as_dict(data)


def write_config_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def config_from_config_json(data: dict, workspace: Path) -> Config:
    provider = as_dict(data.get("provider"))
    wecom = as_dict(data.get("wecom"))
    agent = as_dict(data.get("agent"))
    missing = []
    if not provider.get("api_key"):  # pragma: no cover - 缺配置防御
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
        except (TypeError, ValueError) as exc:  # pragma: no cover - 非整数配置防御
            raise SystemExit(f"{key} 必须是整数") from exc

    temperature_raw = agent.get("temperature")
    try:
        if temperature_raw is not None and str(temperature_raw).strip() != "":
            temperature = float(temperature_raw)
        else:  # pragma: no cover - 未配置 temperature 时读环境变量
            temperature = float(os.environ.get("OPENAI_TEMPERATURE") or "0")
    except ValueError as exc:  # pragma: no cover - 非数字温度防御
        raise SystemExit("temperature 必须是数字") from exc

    return Config(
        api_key=str(provider.get("api_key")),
        base_url=str(provider.get("base_url") or "").strip() or None,
        model=str(provider.get("model")),
        temperature=temperature,
        max_steps=section_int(agent, "max_steps", "AGENT_MAX_STEPS", 1000),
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
        agent_shell=str(agent.get("shell") or os.environ.get("AGENT_SHELL") or "auto"),
    )
