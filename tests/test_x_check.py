from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import ACCESS, CLIENT, REFRESH, SECRET, adapter, settings
from vessel.config import InstanceConfig
from vessel.core.state import DataLock, atomic_write
from vessel.http import TransportError


@pytest.mark.parametrize("identity,expected", [("1000002", 0), ("1000003", 1), (None, 1)])
def test_check_x_account_and_maintenance_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str], config: InstanceConfig,
                                            identity: str | None, expected: int) -> None:
    data_dir = tmp_path / "data"
    transport = FakeTransport([response({"data": {"id": identity, "username": "fictional-username"}})])
    platform = adapter(data_dir, transport)
    if identity is None:
        platform.auth.path.unlink()
    atomic_write(data_dir / "state.json", "sentinel\n")
    selected = replace(config, adapters={"x": settings()}, data_dir=str(data_dir))
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    with DataLock(data_dir):
        assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == expected
    assert (data_dir / "state.json").read_text(encoding="utf-8") == "sentinel\n"
    output = capsys.readouterr().out
    assert all(value not in output for value in (ACCESS, REFRESH, SECRET, "1000002", "1000003", "fictional-username"))
    if identity is not None:
        assert transport.calls[0][0:2] == ("GET", "https://x.example.invalid/2/users/me")
        records = [json.loads(line) for line in (data_dir / "maintenance.jsonl").read_text(encoding="utf-8").splitlines()]
        assert records[0]["category"] == "check_x" and records[0]["usd"] == 0.01
        assert ("X: account matches" if expected == 0 else "X: account does not match") in output
    else:
        assert not transport.calls and "X: no tokens; run x-auth first" in output
        assert not (data_dir / "maintenance.jsonl").exists()


def test_check_missing_x_secrets_and_skip_platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str], config: InstanceConfig) -> None:
    selected = replace(config, adapters={"x": settings()}, data_dir=str(tmp_path / "data"))
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    for name in ("EXAMPLE_X_CLIENT_ID", "EXAMPLE_X_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    args = ["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]
    assert entry.main(args) == 2
    output = capsys.readouterr().out
    assert "EXAMPLE_X_CLIENT_ID" in output and "EXAMPLE_X_CLIENT_SECRET" in output
    assert entry.main([*args, "--skip-platform"]) == 0
    assert not (tmp_path / "data").exists()


def test_check_fake_keeps_existing_secret_requirements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      config: InstanceConfig) -> None:
    selected = replace(config, adapters={"x": {"kind": "fake", "api_key_env": "EXAMPLE_FAKE_KEY"}},
                       data_dir=str(tmp_path / "data"))
    monkeypatch.delenv("EXAMPLE_FAKE_KEY", raising=False)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 0
    assert not (tmp_path / "data").exists()


def test_run_factory_wires_x_and_disabled_adapters_need_no_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                config: InstanceConfig) -> None:
    platform = adapter(tmp_path / "credentials", FakeTransport([response({})]))
    selected = replace(config, adapters={"x": settings()}, data_dir=str(tmp_path / "data"), memory={"kind": "fake"})
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    built = []

    def factory(name: str, settings: dict, path: Path) -> object:
        built.append(name)
        return platform

    monkeypatch.setattr(entry, "build_adapter", factory)
    assert entry.main(["run", "--instance", str(tmp_path), "--once", "--dry-run"]) == 0
    assert built == ["x"] and not (tmp_path / "data/state.json").exists()
    selected = replace(selected, adapters={"x": settings(enabled=False)})
    monkeypatch.delenv("EXAMPLE_X_CLIENT_SECRET")
    assert entry.main(["run", "--instance", str(tmp_path), "--once", "--dry-run"]) == 0
    assert built == ["x"]


@pytest.mark.parametrize("timeout", [False, True])
def test_check_failure_reports_sanitized_status_and_platform_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                capsys: pytest.CaptureFixture[str],
                                                                config: InstanceConfig, timeout: bool) -> None:
    data_dir = tmp_path / "data"
    failure = TransportError(SECRET) if timeout else response({
        "detail": "insufficient scope " + " ".join((ACCESS, REFRESH, SECRET))}, 403)
    transport = FakeTransport([failure])
    platform = adapter(data_dir, transport)
    selected = replace(config, adapters={"x": settings()}, data_dir=str(data_dir))
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    atomic_write(data_dir / "state.json", "sentinel\n")
    with DataLock(data_dir):
        assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 1
    output = capsys.readouterr().out
    assert "X: check failed" in output
    assert ("HTTP unavailable" if timeout else "HTTP 403") in output
    assert ("no response from X (TransportError)" if timeout else "insufficient scope") in output
    assert all(value not in output for value in (ACCESS, REFRESH, SECRET))
    assert (data_dir / "state.json").read_text(encoding="utf-8") == "sentinel\n"
    assert json.loads((data_dir / "maintenance.jsonl").read_text(encoding="utf-8"))["usd"] == 0.01
