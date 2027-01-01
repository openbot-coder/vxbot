"""init_wizard 非交互纯逻辑补齐：落盘、provider 规格/表格、配置展示与完成摘要。"""

from __future__ import annotations

import json
from pathlib import Path

from vxbot import init_wizard as iw


def _full_config() -> dict:
    return {
        "providers": [
            {
                "name": "main",
                "provider_name": "openai",
                "base_url": "https://api.example.com/v1",
                "api_key": "sk-1234567890abcd",
                "models": ["gpt-test", "gpt-mini"],
            },
            {"name": "short", "provider_name": "openai", "api_key": "k1", "models": []},
            {"name": "empty", "provider_name": "openai", "api_key": "", "models": []},
        ],
        "active_provider": "main",
        "active_model": "gpt-test",
        "wecom": {"bot_id": "bot-abc", "secret": "sec-1234567890xyz", "allow_from": ["u1"]},
        "agent": {"event_backend": "nats", "plugins": [{"type": "telegram"}], "context_window": 64000},
    }


class TestPureLogic:
    def test_save_roundtrip(self, tmp_path: Path):
        path = tmp_path / "config.json"
        cfg = {"a": 1}
        iw._save(cfg, path)
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}

    def test_provider_specs_new_and_legacy(self):
        assert len(iw._provider_specs(_full_config())) == 3
        legacy = {"provider": {"provider_name": "openai", "api_key": "sk-x", "model": "m"}}
        assert iw._provider_specs(legacy) == []

    def test_print_provider_table(self, capsys):
        iw._print_provider_table(_full_config())
        out = capsys.readouterr().out
        assert "Providers" in out and "gpt-test" in out and "当前工作模型" in out
        iw._print_provider_table({})
        assert "（无 provider）" in capsys.readouterr().out

    def test_show_config(self, tmp_path: Path, capsys):
        iw.show_config(_full_config(), tmp_path / "config.json")
        out = capsys.readouterr().out
        assert "当前配置" in out and "nats" in out and "bot-abc" in out
        iw.show_config({}, tmp_path / "empty.json")
        out = capsys.readouterr().out
        assert "（未绑定）" in out and "（未设置）" in out

    def test_completion_summary_ready(self, tmp_path: Path):
        text = iw._completion_summary(_full_config(), tmp_path / "config.json")
        assert "配置完整" in text and "main / gpt-test" in text and "bot-abc" in text and "nats" in text

    def test_completion_summary_missing_both(self, tmp_path: Path):
        text = iw._completion_summary({}, tmp_path / "config.json")
        assert "未配置" in text and "provider（大模型必填）" in text and "channel" in text

    def test_completion_summary_ignores_legacy_plugin_field(self, tmp_path: Path):
        """issue #67：agent.plugins 遗留字段被忽略，企微仍是唯一消息来源（缺失即提示）。"""
        cfg = {"agent": {"plugins": [{"type": "email"}]}}
        text = iw._completion_summary(cfg, tmp_path / "config.json")
        assert "channel（企微，唯一消息来源）" in text and "provider（大模型必填）" in text
