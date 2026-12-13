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
@pytest.mark.parametrize("deep_tokens", [None, 64, 256])
def test_thinking_defaults_and_explicit_limits(vendor: str, protocol: str | None, deep_tokens: int | None) -> None:
    value = settings(protocol or "openai_responses", vendor)
    if protocol is None:
        del value["protocol"]
    value["max_tokens"] = 64
    value["thinking"] = {"normal": "low", "deep": "high"}
    if deep_tokens is not None:
        value["thinking"]["deep_max_tokens"] = deep_tokens
    original = deepcopy(value)
    checked = provider_config(value)
    assert checked["thinking"] == {"normal": "low", "deep": "high", "deep_max_tokens": deep_tokens or 64}
    assert value == original


@pytest.mark.parametrize("thinking", [None, [], "low", {}, {"normal": "low"}, {"deep": "high"},
    {"normal": "low", "deep": "low"}, {"normal": "Low", "deep": "high"},
    {"normal": "low2", "deep": "high"}, {"normal": "low", "deep": "high-level"},
    {"normal": " low", "deep": "high"}, {"normal": "low", "deep": ""},
    {"normal": 1, "deep": "high"}, {"normal": "low", "deep": False},
    {"normal": "low", "deep": "high", "unknown": True},
    *[{"normal": "low", "deep": "high", "deep_max_tokens": value} for value in (63, 0, -1, True, 64.0, "256", None)]])
def test_invalid_thinking_is_rejected(thinking: object) -> None:
    with pytest.raises(ConfigError):
        provider_config({"vendor": "fake", "max_tokens": 64, "thinking": thinking})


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
        provider_config({**value, "thinking": {"normal": "low", "deep": "high"}})


def test_config_loader_accepts_thinking_and_retains_old_shape(tmp_path: Path) -> None:
    value: Json = sample()
    old = load_config(save(tmp_path, value)).provider
    assert "thinking" not in old
    value["provider"]["thinking"] = {"normal": "minimal", "deep": "high"}
    checked = load_config(save(tmp_path, value)).provider
    assert checked == {**old, "thinking": {"normal": "minimal", "deep": "high", "deep_max_tokens": old["max_tokens"]}}
