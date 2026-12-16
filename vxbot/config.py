"""配置：环境变量与 config.json 两套来源，产出统一的 Config。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .util import as_dict

CONFIG_NAME = "config.json"


class Config(BaseModel):
    """统一配置（pydantic 模型）：构造即校验类型与取值约束，frozen 不可变。"""

    model_config = ConfigDict(frozen=True)

    api_key: str
    base_url: str | None = None
    model: str
    provider_name: str = "openai"
    temperature: float = 0
    max_steps: int = Field(default=1000, ge=1)
    bash_timeout: int = Field(default=60, ge=1)
    output_limit: int = Field(default=8000, ge=1)
    workdir: str
    state_dir: Path
    wecom_bot_id: str = ""
    wecom_secret: str = ""
    wecom_ws_url: str = "wss://openws.work.weixin.qq.com"
    wecom_heartbeat: int = Field(default=30, ge=1)
    wecom_reconnect_delay: int = Field(default=5, ge=1)
    wecom_max_concurrency: int = Field(default=2, ge=1)
    wecom_bot_name: str = "vxbot"
    wecom_allow_from: str = ""  # 空 = 拒绝所有人；显式 "*" 才开放，userid 列表为白名单
    wecom_task_timeout: int = Field(default=0, ge=0)
    agent_shell: str = "auto"
    compaction_fraction: float = Field(default=0.85, gt=0, le=1)
    # CompactionThreshold 按此窗口估算真实上下文；默认 128000（常见模型窗口）
    context_window: int = Field(default=128000, ge=1)
    # issue #13 压缩治理：预算目标占窗口比例、摘要开关、连续失败转确定性裁剪阈值
    compaction_target_fraction: float = Field(default=0.35, gt=0, le=1)
    compaction_summary: bool = True  # 默认开启主模型事实摘要（D 决议）
    compaction_force_prune_after: int = Field(default=3, ge=1)
    # 轮次截断：历史超过 max_import_rounds 时截到最近 min_keep_rounds 轮
    max_import_rounds: int = Field(default=100, ge=1)
    min_keep_rounds: int = Field(default=50, ge=1)
    log_level: str = "INFO"
    # LLM Wiki 知识库（阶段 1 新增）
    wiki_dir: str = ""  # 空则用 state_dir/wiki
    wiki_stale_days: int = Field(default=90, ge=1)
    wiki_min_trust: str = "unverified"  # unverified | machine-confirmed | human-reviewed
    # 联网工具（primp）：代理绑定与上限
    web_proxy: str = ""
    web_timeout: int = Field(default=30, ge=1)
    web_search_engine: str = "bing"
    web_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1)
    web_max_chars: int = Field(default=20000, ge=1)
    web_allow_local: bool = False
    subagent_max_steps: int = Field(default=20, ge=1)
    # 消息总线：插件列表（spec='module:Class', enabled, options）与 backend
    plugins: list[dict[str, Any]] = Field(default_factory=list)
    event_backend: str = "inprocess"  # inprocess | nats（nats 需可选依赖）
    nats_url: str = "nats://127.0.0.1:4222"

    @field_validator("provider_name")
    @classmethod
    def _normalize_provider(cls, value: str) -> str:
        return (value or "openai").strip().lower() or "openai"

    @model_validator(mode="after")
    def _check_rounds(self) -> "Config":
        if self.min_keep_rounds >= self.max_import_rounds:
            raise ValueError("min_keep_rounds 必须小于 max_import_rounds")
        return self


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or str(default))
    except ValueError as exc:  # pragma: no cover - 非整数环境变量，运行期配置错误
        raise SystemExit(f"{name} 必须是整数") from exc


def _parse_plugins_env(raw: str) -> list[dict[str, Any]]:
    """从环境变量解析插件列表（JSON 数组）；空/非法返回空列表。"""
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:  # pragma: no cover - 配置错误防御
        return []
    if not isinstance(data, list):  # pragma: no cover - 配置错误防御
        return []
    return [item for item in data if isinstance(item, dict)]


def _log_level(agent: dict) -> str:
    from .util import normalize_log_level

    return normalize_log_level(agent.get("log_level") or os.environ.get("AGENT_LOG_LEVEL") or "INFO")


def _summary_flag(value: object, default: bool = True) -> bool:
    """compaction_summary 开关：未设置时默认 True（开启事实摘要）。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def load_config() -> Config:
    """环境变量模式：Docker/一次性任务用。"""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("缺少环境变量 OPENAI_API_KEY")
    try:
        temperature = float(os.environ.get("OPENAI_TEMPERATURE") or "0")
    except ValueError as exc:  # pragma: no cover - 非数字温度，运行期配置错误
        raise SystemExit("OPENAI_TEMPERATURE 必须是数字") from exc
    try:
        compaction_fraction = float(os.environ.get("AGENT_COMPACTION_FRACTION") or "0.85")
    except ValueError as exc:  # pragma: no cover - 非数字阈值，运行期配置错误
        raise SystemExit("AGENT_COMPACTION_FRACTION 必须是数字") from exc
    context_window = env_int("AGENT_CONTEXT_WINDOW", 128000)
    compaction_target_fraction = float(os.environ.get("AGENT_COMPACTION_TARGET_FRACTION") or "0.35")
    compaction_summary = _summary_flag(os.environ.get("AGENT_COMPACTION_SUMMARY"), default=True)
    compaction_force_prune_after = env_int("AGENT_COMPACTION_FORCE_PRUNE_AFTER", 3)
    max_import_rounds = env_int("MAX_IMPORT_ROUNDS", 100)
    min_keep_rounds = env_int("MIN_KEEP_ROUNDS", 50)
    return Config(
        api_key=api_key,
        base_url=os.environ.get("OPENAI_BASE_URL") or None,
        model=os.environ.get("OPENAI_MODEL") or "gpt-4o-mini",
        provider_name=os.environ.get("AGENT_PROVIDER") or "openai",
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
        wecom_allow_from=(os.environ.get("WECOM_ALLOW_FROM") or "").strip(),
        wecom_task_timeout=env_int("WECOM_TASK_TIMEOUT", 0),
        agent_shell=os.environ.get("AGENT_SHELL") or "auto",
        compaction_fraction=compaction_fraction,
        context_window=context_window,
        compaction_target_fraction=compaction_target_fraction,
        compaction_summary=compaction_summary,
        compaction_force_prune_after=compaction_force_prune_after,
        max_import_rounds=max_import_rounds,
        min_keep_rounds=min_keep_rounds,
        log_level=_log_level({}),
        wiki_dir=os.environ.get("AGENT_WIKI_DIR") or "",
        wiki_stale_days=env_int("AGENT_WIKI_STALE_DAYS", 90),
        wiki_min_trust=os.environ.get("AGENT_WIKI_MIN_TRUST") or "unverified",
        web_proxy=(os.environ.get("AGENT_WEB_PROXY") or "").strip(),
        web_timeout=env_int("AGENT_WEB_TIMEOUT", 30),
        web_search_engine=(os.environ.get("AGENT_WEB_SEARCH_ENGINE") or "bing").strip().lower(),
        web_max_bytes=env_int("AGENT_WEB_MAX_BYTES", 5 * 1024 * 1024),
        web_max_chars=env_int("AGENT_WEB_MAX_CHARS", 20000),
        web_allow_local=(os.environ.get("AGENT_WEB_ALLOW_LOCAL") or "").strip().lower() in ("1", "true", "yes", "on"),
        subagent_max_steps=env_int("AGENT_SUBAGENT_MAX_STEPS", 20),
        plugins=_parse_plugins_env(os.environ.get("AGENT_PLUGINS") or ""),
        event_backend=(os.environ.get("AGENT_EVENT_BACKEND") or "inprocess").strip().lower(),
        nats_url=(os.environ.get("AGENT_NATS_URL") or "nats://127.0.0.1:4222").strip(),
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
    try:
        tmp.chmod(0o600)  # 配置含 API Key 与企微 Secret，不能让同机其它用户读到
    except OSError:  # pragma: no cover - Windows 等平台 chmod 限制
        pass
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

    fraction_raw = agent.get("compaction_fraction")
    try:
        if fraction_raw is not None and str(fraction_raw).strip() != "":
            compaction_fraction = float(fraction_raw)
        else:
            compaction_fraction = float(os.environ.get("AGENT_COMPACTION_FRACTION") or "0.85")
    except ValueError as exc:  # pragma: no cover - 非数字阈值防御
        raise SystemExit("compaction_fraction 必须是数字") from exc

    window_raw = agent.get("context_window")
    if window_raw is not None and str(window_raw).strip() != "":
        try:
            context_window = int(window_raw)
        except ValueError:
            raise SystemExit("context_window 必须是正整数") from None
        if context_window < 1:
            raise SystemExit("context_window 必须是正整数")
    else:
        context_window = env_int("AGENT_CONTEXT_WINDOW", 128000)

    return Config(
        api_key=str(provider.get("api_key")),
        base_url=str(provider.get("base_url") or "").strip() or None,
        model=str(provider.get("model")),
        provider_name=str(provider.get("provider_name") or "openai"),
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
        wecom_allow_from=str(wecom.get("allow_from") or os.environ.get("WECOM_ALLOW_FROM") or "").strip(),
        wecom_task_timeout=section_int(wecom, "task_timeout", "WECOM_TASK_TIMEOUT", 0),
        agent_shell=str(agent.get("shell") or os.environ.get("AGENT_SHELL") or "auto"),
        compaction_fraction=compaction_fraction,
        context_window=context_window,
        compaction_target_fraction=float(
            str(agent.get("compaction_target_fraction") or os.environ.get("AGENT_COMPACTION_TARGET_FRACTION") or "0.35")
        ),
        compaction_summary=_summary_flag(agent.get("compaction_summary"), default=True),
        compaction_force_prune_after=section_int(
            agent, "compaction_force_prune_after", "AGENT_COMPACTION_FORCE_PRUNE_AFTER", 3
        ),
        max_import_rounds=section_int(agent, "max_import_rounds", "MAX_IMPORT_ROUNDS", 100),
        min_keep_rounds=section_int(agent, "min_keep_rounds", "MIN_KEEP_ROUNDS", 50),
        log_level=_log_level(agent),
        wiki_dir=str(agent.get("wiki_dir") or os.environ.get("AGENT_WIKI_DIR") or ""),
        wiki_stale_days=section_int(agent, "wiki_stale_days", "AGENT_WIKI_STALE_DAYS", 90),
        wiki_min_trust=str(agent.get("wiki_min_trust") or os.environ.get("AGENT_WIKI_MIN_TRUST") or "unverified"),
        web_proxy=str(agent.get("web_proxy") or os.environ.get("AGENT_WEB_PROXY") or "").strip(),
        web_timeout=section_int(agent, "web_timeout", "AGENT_WEB_TIMEOUT", 30),
        web_search_engine=str(agent.get("web_search_engine") or os.environ.get("AGENT_WEB_SEARCH_ENGINE") or "bing")
        .strip()
        .lower(),
        web_max_bytes=section_int(agent, "web_max_bytes", "AGENT_WEB_MAX_BYTES", 5 * 1024 * 1024),
        web_max_chars=section_int(agent, "web_max_chars", "AGENT_WEB_MAX_CHARS", 20000),
        web_allow_local=agent.get("web_allow_local") is True
        or str(agent.get("web_allow_local") or "").strip().lower() in ("1", "true", "yes", "on"),
        subagent_max_steps=section_int(agent, "subagent_max_steps", "AGENT_SUBAGENT_MAX_STEPS", 20),
        plugins=[p for p in (agent.get("plugins") or []) if isinstance(p, dict)],
        event_backend=str(agent.get("event_backend") or os.environ.get("AGENT_EVENT_BACKEND") or "inprocess")
        .strip()
        .lower(),
        nats_url=str(agent.get("nats_url") or os.environ.get("AGENT_NATS_URL") or "nats://127.0.0.1:4222").strip(),
    )
