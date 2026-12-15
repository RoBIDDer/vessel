from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from tests.fakes.x import settings
from tests.test_config import sample, save
from vessel.adapters import build_adapter
from vessel.adapters.x import XAdapter
from vessel.adapters.x.prices import DEFAULT_PRICES
from vessel.config import ConfigError, adapter_config, load_config
from vessel.fakes import FakeAdapter


def test_x_defaults_and_partial_price_override(tmp_path: Path) -> None:
    data = sample()
    data["adapters"]["x"] = {key: value for key, value in settings().items()
                             if key not in {"poll", "base_url", "authorize_url", "redirect_uri"}}
    data["adapters"]["x"]["prices"] = {"like": 0}
    result = load_config(save(tmp_path, data)).adapters["x"]
    assert result["poll"] == {"mention_page_size": 20}
    assert result["watch_minutes"] == 10.0
    assert result["timeout_seconds"] == 30 and result["target_stop_hours"] == 24 and result["enabled"] is True
    assert result["base_url"].startswith("https://") and result["authorize_url"].startswith("https://")
    assert result["redirect_uri"].endswith("/callback")
    assert result["prices"] == {**DEFAULT_PRICES, "like": 0}


@pytest.mark.parametrize("key", ["account_id", "client_id_env", "client_secret_env"])
def test_x_required_keys(tmp_path: Path, key: str) -> None:
    data = sample()
    data["adapters"]["x"] = settings()
    del data["adapters"]["x"][key]
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("change", [
    {"account_id": 1000002}, {"account_id": "x:1000002"}, {"account_id": ""}, {"account_id": True},
    {"enabled": 1}, {"client_id_env": "bad-name"}, {"client_secret_env": ""}, {"extra": 1},
    {"timeout_seconds": 0}, {"target_stop_hours": -1}, {"prices": {"extra": 1}}, {"prices": {"like": -1}},
    {"watch_minutes": 0}, {"watch_minutes": -1}, {"watch_minutes": 721}, {"watch_minutes": False},
    {"watch_minutes": "1"}, {"watch_minutes": float("nan")}, {"watch_minutes": float("inf")},
    {"prices": {"like": True}}, {"prices": {"like": float("inf")}},
    {"poll": {"mention_page_size": 4}}, {"poll": {"mention_page_size": 101}}, {"poll": {"dm_page_size": 0}},
    {"poll": {"dm_page_size": 101}}, {"poll": {"max_pages": 0}}, {"poll": {"max_pages": 11}},
    {"poll": {"max_pages": True}}, {"poll": {"other": 1}}, {"redirect_uri": "invalid"},
    {"poll": {"dm_page_size": 10}}, {"poll": {"max_pages": 3}},
    {"base_url": "https://x.example.invalid?token=fictional"}, {"authorize_url": "https://x.example.invalid/#fragment"},
    {"base_url": "https://fictional@x.example.invalid"}, {"base_url": "https://x.example.invalid:0"},
])
def test_x_invalid_configuration(tmp_path: Path, change: dict) -> None:
    data = sample()
    data["adapters"]["x"] = {**settings(), **deepcopy(change)}
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_x_name_and_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = sample()
    data["adapters"] = {"other": settings()}
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", "fictional-client")
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", "fictional-secret")
    api = build_adapter("x", settings(), tmp_path)
    assert isinstance(api, XAdapter) and api.watch_minutes == 10
    custom = build_adapter("x", adapter_config("x", settings(watch_minutes=720)), tmp_path)
    assert isinstance(custom, XAdapter) and custom.watch_minutes == 720


def test_fake_watch_configuration_and_factory(tmp_path: Path) -> None:
    assert adapter_config("x", {"kind": "fake"}) == {"kind": "fake"}
    default = build_adapter("x", {"kind": "fake"}, tmp_path)
    assert isinstance(default, FakeAdapter) and default.watch_minutes == 1
    custom = build_adapter("x", adapter_config("x", {"kind": "fake", "watch_minutes": 0.5}), tmp_path)
    assert isinstance(custom, FakeAdapter) and custom.watch_minutes == 0.5
    for bad in (0, -1, 721, True, "1", None, float("inf"), float("nan")):
        with pytest.raises(ConfigError, match="watch_minutes"):
            adapter_config("x", {"kind": "fake", "watch_minutes": bad})
