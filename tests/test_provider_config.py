from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_config import sample, save
from tests.test_providers import settings
from vessel.config import ConfigError, load_config, memory_config, resolve_secret


@pytest.mark.parametrize("key", ["vendor", "base_url", "model", "api_key_env", "prices"])
def test_real_provider_requires_fields(tmp_path: Path, key: str) -> None:
    data = sample()
    data["provider"] = settings("openai_chat")
    del data["provider"][key]
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("key", ["in_per_mtok", "out_per_mtok"])
def test_input_and_output_prices_required(tmp_path: Path, key: str) -> None:
    data = sample()
    data["provider"] = settings("openai_chat")
    del data["provider"]["prices"][key]
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("url,valid", [("https://llm.example.invalid/v1", True),
    ("http://localhost:8000/v1", True), ("http://127.0.0.1:8000", True), ("http://[::1]:8000", True),
    ("http://host.docker.internal:8000", True), ("http://llm.example.invalid", False),
    ("ftp://llm.example.invalid", False), ("https://", False), ("https://name:password@llm.example.invalid", False)])
@pytest.mark.parametrize("section,key", [("provider", "base_url"), ("memory", "url")])
def test_service_url_rules(tmp_path: Path, url: str, valid: bool, section: str, key: str) -> None:
    data = sample()
    data["provider"] = settings("gemini")
    data["memory"] = {"kind": "openviking", "url": "https://ov.example.invalid", "api_key_env": "EXAMPLE_OV_KEY",
                      "root_uri": "viking://user/example/memories/example/"}
    data[section][key] = url
    if valid:
        assert load_config(save(tmp_path, data))
    else:
        with pytest.raises(ConfigError):
            load_config(save(tmp_path, data))


@pytest.mark.parametrize("root", ["https://ov.example.invalid/", "viking://user/example", "viking://user//example/",
                                  "viking://user/example/../", "viking://user/example\\notes/", "viking:///example/"])
def test_invalid_memory_roots(root: str) -> None:
    with pytest.raises(ConfigError):
        memory_config({"kind": "openviking", "url": "https://ov.example.invalid", "api_key_env": "EXAMPLE_OV_KEY", "root_uri": root})


@pytest.mark.parametrize("key", ["url", "root_uri", "api_key_env"])
def test_openviking_requires_connection_fields(key: str) -> None:
    config = {"kind": "openviking", "url": "https://ov.example.invalid", "root_uri": "viking://user/example/memories/example/",
              "api_key_env": "EXAMPLE_OV_KEY"}
    del config[key]
    with pytest.raises(ConfigError):
        memory_config(config)


def test_price_defaults_timeouts_and_missing_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = sample()
    data["provider"] = settings("anthropic_messages")
    for key in ("cached_per_mtok", "cache_write_per_mtok"):
        del data["provider"]["prices"][key]
    config = load_config(save(tmp_path, data))
    assert config.provider["prices"]["cached_per_mtok"] == config.provider["prices"]["in_per_mtok"]
    assert config.provider["prices"]["cache_write_per_mtok"] == config.provider["prices"]["in_per_mtok"]
    assert config.provider["timeout_seconds"] == 60 and config.memory["timeout_seconds"] == 30
    monkeypatch.delenv("EXAMPLE_LLM_KEY", raising=False)
    with pytest.raises(ConfigError, match="EXAMPLE_LLM_KEY") as error:
        resolve_secret("EXAMPLE_LLM_KEY")
    assert "fictional-special-key-marker" not in str(error.value)


@pytest.mark.parametrize("section,key,value", [("provider", "vendor", "OpenAI"), ("provider", "protocol", "unknown"),
    ("provider", "timeout_seconds", 0), ("memory", "timeout_seconds", -1), ("provider", "max_tokens", True)])
def test_invalid_provider_and_memory_fields(tmp_path: Path, section: str, key: str, value: object) -> None:
    data = sample()
    data[section][key] = value
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))
