"""企微 OpenAPI Token：获取与缓存，有效期 1 天，失败时强制刷新。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
import urllib.request
from pathlib import Path

logger = logging.getLogger(__name__)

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
            self.cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.cache_path.parent.chmod(0o700)
            tmp = self.cache_path.with_suffix(".tmp")
            payload = json.dumps({"bot_id": self.bot_id, "access_token": token, "expires_at": self._expires_at})
            tmp.write_text(payload, encoding="utf-8")
            tmp.replace(self.cache_path)
            try:
                self.cache_path.chmod(0o600)
            except OSError:  # pragma: no cover - Windows 等平台 chmod 限制
                pass
        except OSError as exc:  # pragma: no cover - 缓存写失败不影响运行
            logger.warning(f"WeCom token 缓存写入失败（不影响使用）：{exc}")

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
