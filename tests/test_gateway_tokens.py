"""TokenRegistry 与内核哈希 token 授权测试（issue #53 决策 10）。"""

from __future__ import annotations

import json
import stat

import pytest

from vxbot.bus import EventBus
from vxbot.gateway.contract import GatewayEnvelope, TokenSpec
from vxbot.gateway.kernel import GatewayKernel
from vxbot.gateway.tokens import TokenRegistry, hash_token


def test_add_persists_only_hash_and_mode_600(tmp_path):
    path = tmp_path / "state" / "gateway_tokens.json"
    reg = TokenRegistry(path)
    raw = reg.add("prod", allowed_targets=("chat-1",), allowed_ops=("outbound.notify",), ttl=None)

    assert len(raw) >= 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text(encoding="utf-8")
    assert raw not in text
    assert hash_token(raw) in text
    assert json.loads(text)["tokens"][0]["allowed_targets"] == ["chat-1"]

    # 重载后摘要仍在，可用明文通过内核授权
    reg2 = TokenRegistry(path)
    specs = reg2.specs()
    assert len(specs) == 1
    assert specs[0].token == hash_token(raw)
    assert specs[0].allowed_ops == ("outbound.notify",)
    kernel = GatewayKernel(EventBus(), tokens={s.token: s for s in specs}, enforce_token=True)
    env = GatewayEnvelope(topic="outbound.notify", payload={"target": "chat-1"}, auth={"token": raw})
    assert kernel.authorize(env, target="chat-1", op="outbound.notify") is None


def test_registry_reload_existing_empty_and_missing_fields(tmp_path):
    path = tmp_path / "gateway_tokens.json"
    path.write_text("", encoding="utf-8")
    reg = TokenRegistry(path)
    assert reg.list_entries() == []
    path.write_text(json.dumps({"tokens": [{"name": "legacy", "token_hash": "abc"}]}), encoding="utf-8")
    reg = TokenRegistry(path)
    entry = reg.list_entries(now=10.0)[0]
    assert entry["name"] == "legacy" and entry["expired"] is False
    assert entry["allowed_targets"] == [] and entry["allowed_ops"] == []
    assert entry["created_at"] == 0.0 and entry["expires_at"] is None


def test_add_rejects_empty_or_duplicate_and_revoke(tmp_path):
    reg = TokenRegistry(tmp_path / "t.json")
    with pytest.raises(ValueError, match="为空或已存在"):
        reg.add("   ")
    reg.add("ops")
    with pytest.raises(ValueError, match="为空或已存在"):
        reg.add("ops")
    assert reg.revoke("unknown") is False
    assert reg.revoke("ops") is True
    assert reg.list_entries() == []


def test_expiry_and_ttl_filter(tmp_path):
    reg = TokenRegistry(tmp_path / "t.json")
    reg.add("short", ttl=10.0, now=100.0)
    reg.add("forever", now=100.0)
    assert [e["name"] for e in reg.list_entries(now=105.0) if not e["expired"]] == ["short", "forever"]
    assert reg.list_entries(now=200.0)[0]["expired"] is True
    assert len(reg.specs(now=105.0)) == 2
    assert [s for s in reg.specs(now=200.0) if s.expires_at is None] and len(reg.specs(now=200.0)) == 1


def test_kernel_authorize_accepts_legacy_plaintext_and_rejects_unknown():
    kernel = GatewayKernel(EventBus(), tokens={"plain-secret": TokenSpec(token="plain-secret")}, enforce_token=True)
    env = GatewayEnvelope(topic="outbound.notify", payload={}, auth={"token": "plain-secret"})
    assert kernel.authorize(env, target="", op="outbound.notify") is None
    with pytest.raises(PermissionError, match="未知 token"):
        kernel.authorize(
            GatewayEnvelope(topic="outbound.notify", payload={}, auth={"token": "bad"}), target="", op="outbound.notify"
        )
