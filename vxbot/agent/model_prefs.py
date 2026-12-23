"""工作模型偏好：会话级 / 全局级覆盖，持久化到 state_dir/model_prefs.json。

- 全局默认仍由 config.json 的 active_provider/active_model 决定（init 管理）。
- 本文件只存「运行时切换」：global 层对所有会话生效，scopes 层仅对单个 scope 生效。
- 优先级：scopes[scope] > global > config.json active_*。
- 原子写 + 进程内锁，避免并发会话写坏文件；不修改 config.json。
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

from ..util import as_dict

PREFS_NAME = "model_prefs.json"
GLOBAL_KEY = "global"
SCOPES_KEY = "scopes"

_LOCK = threading.Lock()


def _prefs_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / PREFS_NAME


def read_prefs(state_dir: Path | str) -> dict[str, Any]:
    """读取偏好文件；不存在/损坏返回空结构。"""
    path = _prefs_path(state_dir)
    if not path.exists():
        return {GLOBAL_KEY: {}, SCOPES_KEY: {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):  # pragma: no cover - 配置损坏防御
        return {GLOBAL_KEY: {}, SCOPES_KEY: {}}
    data = as_dict(data)
    return {
        GLOBAL_KEY: as_dict(data.get(GLOBAL_KEY)),
        SCOPES_KEY: as_dict(data.get(SCOPES_KEY)),
    }


def _write_prefs(state_dir: Path | str, prefs: dict[str, Any]) -> None:
    path = _prefs_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(prefs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:  # pragma: no cover - 平台 chmod 限制
        tmp.chmod(0o600)
    except OSError:  # pragma: no cover - 平台 chmod 限制
        pass
    os.replace(tmp, path)


def get_override(state_dir: Path | str, scope: str) -> dict[str, str] | None:
    """返回该 scope 生效的覆盖（scopes[scope] 优先，其次 global），无则 None。

    只接受同时含 provider 或 model 之一的有效条目；缺字段由 resolve_active 回落。
    """
    prefs = read_prefs(state_dir)
    raw = as_dict(prefs[SCOPES_KEY].get(scope)) if scope else {}
    if not raw:
        raw = prefs[GLOBAL_KEY]
    provider = str(raw.get("provider") or "").strip().lower()
    model = str(raw.get("model") or "").strip()
    if not provider and not model:
        return None
    result: dict[str, str] = {}
    if provider:
        result["provider"] = provider
    if model:
        result["model"] = model
    return result


def set_override(
    state_dir: Path | str,
    scope: str,
    provider: str,
    model: str,
    *,
    global_scope: bool = False,
) -> dict[str, Any]:
    """写入一条覆盖。global_scope=True 写 global 层，否则写 scopes[scope]。

    scope 为空且非 global 时拒绝（避免污染空 scope 键）。返回写入后的偏好快照。
    """
    target = GLOBAL_KEY if global_scope else str(scope).strip()
    if not target:
        raise ValueError("会话级切换需要非空 scope")
    with _LOCK:
        prefs = read_prefs(state_dir)
        entry = {
            "provider": str(provider or "").strip().lower(),
            "model": str(model or "").strip(),
        }
        if global_scope:
            prefs[GLOBAL_KEY] = entry
        else:
            prefs[SCOPES_KEY][target] = entry
        _write_prefs(state_dir, prefs)
    return prefs


def clear_override(state_dir: Path | str, scope: str, *, global_scope: bool = False) -> bool:
    """清除一条覆盖，返回是否确实删除了条目。"""
    target = GLOBAL_KEY if global_scope else str(scope).strip()
    with _LOCK:
        prefs = read_prefs(state_dir)
        if global_scope:
            existed = bool(prefs[GLOBAL_KEY])
            prefs[GLOBAL_KEY] = {}
        else:
            existed = target in prefs[SCOPES_KEY]
            prefs[SCOPES_KEY].pop(target, None)
        if existed:
            _write_prefs(state_dir, prefs)
    return existed


def list_overrides(state_dir: Path | str) -> dict[str, Any]:
    """返回可读的覆盖快照（global + 各 scope）。"""
    return read_prefs(state_dir)
