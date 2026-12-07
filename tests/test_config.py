from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

import pytest
import yaml

from tests.conftest import ROOT
from vessel.config import ConfigError, load_config, resolve_secret
from vessel.core.state import atomic_write


def sample() -> dict:
    return yaml.safe_load((ROOT / "instances/example/instance.yaml").read_text(encoding="utf-8"))


def save(tmp_path: Path, data: dict) -> Path:
    atomic_write(tmp_path / "instance.yaml", yaml.safe_dump(data, allow_unicode=True))
    return tmp_path


@pytest.mark.parametrize("section", [None, "provider", "memory", "heartbeat", "budget", "backoff", "adapter", "prices"])
def test_unknown_keys_are_rejected(tmp_path: Path, section: str | None) -> None:
    data = sample()
    if section is None:
        target = data
    elif section == "adapter":
        target = data["adapters"]["x"]
    elif section == "prices":
        target = data["adapters"]["x"]["prices"]
    else:
        target = data[section]
    target["unexpected"] = "dummy"
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("key", ["name", "timezone", "owner", "provider", "memory", "adapters", "budget", "heartbeat", "guards"])
def test_missing_required_keys(tmp_path: Path, key: str) -> None:
    data = sample()
    del data[key]
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_environment_names_are_stored_without_resolving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_MODEL_API_KEY", "fictional-secret-value")
    loaded = load_config(save(tmp_path, sample()))
    assert loaded.provider["api_key_env"] == "EXAMPLE_MODEL_API_KEY"
    assert "fictional-secret-value" not in repr(asdict(loaded))
    assert resolve_secret("EXAMPLE_MODEL_API_KEY") == "fictional-secret-value"
    monkeypatch.delenv("EXAMPLE_MODEL_API_KEY")
    with pytest.raises(ConfigError):
        resolve_secret("EXAMPLE_MODEL_API_KEY")


@pytest.mark.parametrize("section,key,value", [
    ("provider", "api_key", "fictional-secret-value"), ("provider", "api_key_env", "not-a-name"),
    ("provider", "kind", "openai_compat"), ("memory", "kind", "openviking"),
    ("heartbeat", "minutes", 0),
    ("heartbeat", "jitter", 2), ("heartbeat", "settlement_time", "25:00"),
    ("heartbeat", "seen_retention_days", 0), ("heartbeat", "seen_retention_days", -1),
    ("heartbeat", "seen_retention_days", True), ("heartbeat", "seen_retention_days", 1.5),
    ("budget", "usd_per_month", float("nan")), ("budget", "usd_per_month", -1),
])
def test_invalid_fields(tmp_path: Path, section: str, key: str, value: object) -> None:
    data = sample()
    data[section][key] = value
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_duplicate_yaml_keys_rejected(tmp_path: Path) -> None:
    atomic_write(tmp_path / "instance.yaml", "name: example\nname: second\n")
    with pytest.raises(ConfigError):
        load_config(tmp_path)


def test_owner_ids_must_be_quoted_strings(tmp_path: Path) -> None:
    data = sample()
    data["owner"]["x"] = 1000001
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_seen_retention_default_and_override(tmp_path: Path) -> None:
    data = sample()
    data["heartbeat"].pop("seen_retention_days", None)
    assert load_config(save(tmp_path, data)).heartbeat.seen_retention_days == 14
    data["heartbeat"]["seen_retention_days"] = 3
    assert load_config(save(tmp_path, data)).heartbeat.seen_retention_days == 3


def test_unsupported_adapter_error_identifies_plugin(tmp_path: Path) -> None:
    data = sample()
    data["adapters"]["x"] = {"kind": "unknown"}
    with pytest.raises(ConfigError, match="^Unsupported plugin kind: adapter$"):
        load_config(save(tmp_path, data))


def test_configured_guards_error_explains_supported_setup(tmp_path: Path) -> None:
    data = sample()
    data["guards"] = ["example"]
    with pytest.raises(ConfigError, match="^Configured guards must be empty; guards can only be injected programmatically$"):
        load_config(save(tmp_path, data))

