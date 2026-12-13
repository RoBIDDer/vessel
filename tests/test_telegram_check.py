"""Telegram-only diagnostics never fetch messages or reveal the token."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.fakes.telegram import TOKEN, adapter, ok, settings
from tests.fakes.transport import FakeTransport, response
from vessel.config import InstanceConfig
from vessel.http import HttpResponse, TransportError


@pytest.mark.parametrize("mode,expected", [("success", 0), ("webhook", 1), ("unauthorized", 1),
    ("disconnect", 1), ("invalid", 1), ("bad_identity", 1), ("bad_webhook", 1)])
def test_check_telegram_only_success_webhook_and_sanitized_failures(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], mode: str, expected: int) -> None:
    first = (TransportError(TOKEN) if mode == "disconnect" else
             response({"ok": False, "error_code": 401, "description": "invalid " + TOKEN}, 401) if mode == "unauthorized" else
             HttpResponse(200, {}, TOKEN.encode()) if mode == "invalid" else
             ok({"username": TOKEN if mode == "bad_identity" else "example_bot"}))
    second = ok({"url": f"https://webhook.example.invalid/{TOKEN}"} if mode == "webhook" else
                {} if mode == "bad_webhook" else {"url": ""})
    transport = FakeTransport([first, second])
    platform = adapter(tmp_path / "data", transport)
    selected = replace(config, adapters={"telegram": settings()}, data_dir=str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == expected
    output = capsys.readouterr().out
    assert TOKEN not in output and "getUpdates" not in " ".join(call[1] for call in transport.calls)
    assert not (tmp_path / "data").exists()
    if mode in {"success", "webhook", "bad_webhook"}:
        assert "Telegram: token works; bot @example_bot" in output
        assert [call[1].rsplit("/", 1)[1] for call in transport.calls] == ["getMe", "getWebhookInfo"]
    if mode == "webhook":
        assert "Telegram: a webhook is set, so messages cannot be collected" in output
        assert "webhook.example.invalid" not in output
    elif expected:
        assert "Telegram: check failed; HTTP" in output


def test_check_missing_secret_skip_platform_and_disabled_need_no_network_or_secret(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    selected = replace(config, adapters={"telegram": settings()}, data_dir=str(tmp_path / "data"))
    monkeypatch.delenv("EXAMPLE_TELEGRAM_TOKEN", raising=False)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    args = ["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]
    assert entry.main(args) == 2
    assert "Missing environment variable: EXAMPLE_TELEGRAM_TOKEN" in capsys.readouterr().out
    assert entry.main([*args, "--skip-platform"]) == 0
    selected = replace(selected, adapters={"telegram": settings(enabled=False)})
    assert entry.main(args) == 0 and not (tmp_path / "data").exists()
