"""Strict thinking configuration and compatibility with vendor defaults."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

from tests.test_config import sample, save
from tests.test_providers import settings
from vessel.config import ConfigError, load_config, provider_config
from vessel.types import Json


@pytest.mark.parametrize("vendor,protocol", [("fake", None), ("openai", None), ("xai", None),
    ("google", None), ("other", "openai_responses"), ("other", "gemini"), ("anthropic", "gemini")])
@pytest.mark.parametrize("limits", [None, {}, {"high": 64}, {"medium": 128}, {"low": 96, "medium": 128, "high": 256}])
def test_thinking_defaults_and_explicit_limits(vendor: str, protocol: str | None, limits: Json | None) -> None:
    value = settings(protocol or "openai_responses", vendor)
    if protocol is None:
        del value["protocol"]
    value["max_tokens"] = 64
    value["thinking"] = {"levels": ["low", "medium", "high"]}
    if limits is not None:
        value["thinking"]["max_tokens"] = limits
    original = deepcopy(value)
    checked = provider_config(value)
    assert checked["thinking"] == {"levels": ["low", "medium", "high"],
        "max_tokens": {level: (limits or {}).get(level, 64) for level in ("low", "medium", "high")}}
    assert value == original


@pytest.mark.parametrize("thinking", [None, [], "low", {}, {"max_tokens": {}},
    *[{"levels": levels} for levels in (None, "low", {}, (), [], ["low"], ["low", "low"],
        ["low", "high", "low"], ["Low", "high"], ["low2", "high"], ["low", "high-level"],
        [" low", "high"], ["low", ""], [1, "high"], ["low", False], ["low", []])],
    {"levels": ["low", "high"], "unknown": True},
    *[{"levels": ["low", "high"], "max_tokens": limits} for limits in (None, [], 64,
        {"other": 128}, {1: 128}, {"low": 63}, {"high": 0}, {"high": -1}, {"high": True},
        {"high": 64.0}, {"high": "256"}, {"high": None})]])
def test_invalid_thinking_is_rejected(thinking: object) -> None:
    with pytest.raises(ConfigError):
        provider_config({"vendor": "fake", "max_tokens": 64, "thinking": thinking})


@pytest.mark.parametrize("key,value", [("normal", "low"), ("deep", "high"), ("deep_max_tokens", 256)])
@pytest.mark.parametrize("with_levels", [False, True])
def test_legacy_keys_are_unknown(key: str, value: object, with_levels: bool) -> None:
    thinking = {key: value, **({"levels": ["low", "high"]} if with_levels else {})}
    with pytest.raises(ConfigError, match="Unknown configuration key in provider.thinking"):
        provider_config({"vendor": "fake", "thinking": thinking})


@pytest.mark.parametrize("vendor,protocol", [("other", "openai_chat"), ("openai", "openai_chat"),
    ("google", "anthropic_messages"), ("other", "anthropic_messages"), ("anthropic", None),
    ("other", None), ("openrouter", None)])
def test_unsupported_explicit_and_default_protocols(vendor: str, protocol: str | None) -> None:
    value = settings(protocol or "openai_chat", vendor)
    if protocol is None:
        del value["protocol"]
    # Existing configurations remain accepted until thinking is requested.
    assert "thinking" not in provider_config(value)
    with pytest.raises(ConfigError, match="unsupported"):
        provider_config({**value, "thinking": {"levels": ["low", "high"]}})


def test_config_loader_accepts_thinking_and_retains_old_shape(tmp_path: Path) -> None:
    value: Json = sample()
    old = load_config(save(tmp_path, value)).provider
    assert "thinking" not in old
    value["provider"]["thinking"] = {"levels": ["minimal", "high"]}
    checked = load_config(save(tmp_path, value)).provider
    assert checked == {**old, "thinking": {"levels": ["minimal", "high"],
        "max_tokens": {"minimal": old["max_tokens"], "high": old["max_tokens"]}}}
