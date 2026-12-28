"""Gateway token 登记表：明文仅签发时返回一次，落盘只存 SHA-256 摘要（决策 10）。

token 文件权限固定 600，不写进 git / events.db / 日志；内核 authorize 对
明文 token 做哈希比对，兼容存量明文 TokenSpec 单测。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from vxbot.gateway.contract import TokenSpec


@dataclass(frozen=True)
class TokenRecord:
    name: str
    token_hash: str
    allowed_targets: tuple[str, ...] = ()
    allowed_ops: tuple[str, ...] = ()
    expires_at: float | None = None
    created_at: float = field(default_factory=time.time)


def hash_token(raw: str) -> str:
    """明文 token -> SHA-256 摘要（唯一允许落盘的形式）。"""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class TokenRegistry:
    """本地 token 登记表（mode 600 JSON，仅存摘要与权限范围）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._records: dict[str, TokenRecord] = {}
        if self.path.exists():
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            for item in data.get("tokens", []):
                rec = TokenRecord(
                    name=item["name"],
                    token_hash=item["token_hash"],
                    allowed_targets=tuple(item.get("allowed_targets", [])),
                    allowed_ops=tuple(item.get("allowed_ops", [])),
                    expires_at=item.get("expires_at"),
                    created_at=item.get("created_at", 0.0),
                )
                self._records[rec.name] = rec

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "tokens": [
                        {
                            "name": r.name,
                            "token_hash": r.token_hash,
                            "allowed_targets": list(r.allowed_targets),
                            "allowed_ops": list(r.allowed_ops),
                            "expires_at": r.expires_at,
                            "created_at": r.created_at,
                        }
                        for r in self._records.values()
                    ]
                },
                fh,
                ensure_ascii=False,
                indent=2,
            )
        os.chmod(self.path, 0o600)

    def add(
        self,
        name: str,
        *,
        allowed_targets: tuple[str, ...] = (),
        allowed_ops: tuple[str, ...] = (),
        ttl: float | None = None,
        now: float | None = None,
    ) -> str:
        """签发新 token，返回明文（仅此一次）；重名或空名拒绝。"""
        clean = name.strip()
        if not clean or clean in self._records:
            raise ValueError(f"token 名称为空或已存在：{name!r}")
        raw = secrets.token_urlsafe(32)
        ts = now if now is not None else time.time()
        self._records[clean] = TokenRecord(
            name=clean,
            token_hash=hash_token(raw),
            allowed_targets=tuple(allowed_targets),
            allowed_ops=tuple(allowed_ops),
            expires_at=ts + ttl if ttl is not None else None,
            created_at=ts,
        )
        self._save()
        return raw

    def revoke(self, name: str) -> bool:
        """吊销 token；返回是否确有记录被移除。"""
        existed = self._records.pop(name, None) is not None
        if existed:
            self._save()
        return existed

    def list_entries(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """列出元数据（绝不含 token 明文或摘要）。"""
        ts = now if now is not None else time.time()
        return [
            {
                "name": r.name,
                "allowed_targets": list(r.allowed_targets),
                "allowed_ops": list(r.allowed_ops),
                "expires_at": r.expires_at,
                "created_at": r.created_at,
                "expired": r.expires_at is not None and ts >= r.expires_at,
            }
            for r in self._records.values()
        ]

    def specs(self, *, now: float | None = None) -> tuple[TokenSpec, ...]:
        """转成内核 TokenSpec（token 字段为摘要；过期记录过滤）。"""
        ts = now if now is not None else time.time()
        return tuple(
            TokenSpec(
                token=r.token_hash,
                allowed_targets=r.allowed_targets,
                allowed_ops=r.allowed_ops,
                expires_at=r.expires_at,
            )
            for r in self._records.values()
            if r.expires_at is None or ts < r.expires_at
        )
