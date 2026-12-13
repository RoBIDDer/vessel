"""Every self-check thinking level, replay alternatives, vision and maintenance costs."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW
from tests.fakes import FakeProvider
from tests.fakes.transport import FakeTransport, response
from tests.test_check import check_payload
from tests.test_providers import FICTIONAL_KEY, PROTOCOLS, settings
from tests.test_thinking_sessions import TokenCostProvider, thinking_config
from vessel.config import InstanceConfig, provider_config
from vessel.providers import build_provider
from vessel.types import ChatResult, Json, ProviderError, ToolCall, ToolSpec


def costs(directory: Path) -> list[float]:
    return [json.loads(line)["usd"] for line in (directory / "maintenance.jsonl").read_text(encoding="utf-8").splitlines()]


def echo() -> ChatResult:
    return ChatResult(tool_calls=(ToolCall("echo", "check_echo", {"text": "ok"}),), cost_usd=0.01,
                      provider_state={"protocol": "example", "data": [{"signature": "opaque-example"}]})


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_check_switches_levels_replays_native_state_and_uses_first_level_vision(tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch,
                                                                            capsys: pytest.CaptureFixture[str],
                                                                            config: InstanceConfig, protocol: str,
                                                                            mode: str) -> None:
    first = check_payload(protocol, tool=mode == "replay")
    if protocol == "openai_chat":
        first["choices"][0]["message"]["reasoning_content"] = "Unchanged reasoning\n原样"
    transport = FakeTransport([response(first), *[response(check_payload(protocol, tool=False)) for _ in range(4)]])
    selected = replace(config, provider=provider_config({**settings(protocol), "max_tokens": 64,
        "thinking": {"levels": ["low", "medium", "high", "xhigh"],
                     "max_tokens": {"low": 96, "medium": 128, "high": 256, "xhigh": 512}}}))
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(selected.provider, transport)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.check_instance(selected, tmp_path, skip_model=False, skip_memory=True,
                                skip_platform=True, skip_replay=mode == "skip") == 0
    assert len(transport.calls) == 5 and not transport.responses
    bodies = [transport.body(index) for index in range(5)]
    levels = ["low", "medium", "high", "xhigh"] if mode == "skip" else ["low", "xhigh", "medium", "high"]
    tokens = selected.provider["thinking"]["max_tokens"]
    if protocol == "openai_responses":
        assert [body["reasoning"] for body in bodies] == [{"effort": level} for level in [*levels, "low"]]
        assert [body["max_output_tokens"] for body in bodies] == [tokens[level] for level in [*levels, "low"]]
        if mode == "replay":
            assert bodies[1]["input"][1:-1] == first["output"]
            assert bodies[1]["input"][-1]["call_id"] == "c1"
        else:
            assert bodies[1]["input"] == [{"role": "user", "content": "ping"}]
        assert all(body["input"] == [{"role": "user", "content": "ping"}] for body in bodies[2:-1])
        assert bodies[-1]["input"][0]["content"][-1]["type"] == "input_image"
    elif protocol == "gemini":
        assert [body["generationConfig"] for body in bodies] == [
            {"maxOutputTokens": tokens[level], "thinkingConfig": {"thinkingLevel": level}}
            for level in [*levels, "low"]]
        if mode == "replay":
            assert bodies[1]["contents"][1]["parts"] == first["candidates"][0]["content"]["parts"]
            assert bodies[1]["contents"][-1]["parts"][0]["functionResponse"]["id"] == "c1"
        else:
            assert bodies[1]["contents"] == [{"role": "user", "parts": [{"text": "ping"}]}]
        assert all(body["contents"] == [{"role": "user", "parts": [{"text": "ping"}]}] for body in bodies[2:-1])
        assert "inline_data" in bodies[-1]["contents"][0]["parts"][-1]
    elif protocol == "anthropic_messages":
        assert [body["output_config"] for body in bodies] == [{"effort": level} for level in [*levels, "low"]]
        assert [body["max_tokens"] for body in bodies] == [tokens[level] for level in [*levels, "low"]]
        assert all("thinking" not in body for body in bodies)
        if mode == "replay":
            assert bodies[1]["messages"][1]["content"] == first["content"]
            tool = bodies[1]["messages"][-1]["content"][0]
            assert tool["tool_use_id"] == "c1" and json.loads(tool["content"]) == {"echo": "ok"}
        else:
            assert bodies[1]["messages"] == [{"role": "user", "content": "ping"}]
        assert all(body["messages"] == [{"role": "user", "content": "ping"}] for body in bodies[2:-1])
        assert bodies[-1]["messages"][0]["content"][-1]["type"] == "image"
    else:
        assert [body["reasoning_effort"] for body in bodies] == [*levels, "low"]
        assert [body["max_tokens"] for body in bodies] == [tokens[level] for level in [*levels, "low"]]
        if mode == "replay":
            assert bodies[1]["messages"][2]["reasoning_content"] == first["choices"][0]["message"]["reasoning_content"]
            tool = bodies[1]["messages"][-1]
            assert tool["tool_call_id"] == "c1" and json.loads(tool["content"]) == {"echo": "ok"}
        else:
            assert bodies[1]["messages"][1:] == [{"role": "user", "content": "ping"}]
        assert all(body["messages"][1:] == [{"role": "user", "content": "ping"}] for body in bodies[2:-1])
        assert bodies[-1]["messages"][1]["content"][-1]["type"] == "image_url"
    assert ("tools" in bodies[0]) == (mode != "skip")
    assert ("tools" in bodies[1]) == (mode == "replay") and all("tools" not in body for body in bodies[2:])
    assert costs(tmp_path) == [0.01 if mode == "replay" else 0.02, 0.02, 0.02, 0.02, 0.02]
    output = capsys.readouterr().out
    model_lines = [line for line in output.splitlines() if line.startswith("Model:")]
    assert len(model_lines) == 4 and all(f"thinking={level} " in line for level, line in zip(levels, model_lines))
    expected = {"replay": "Replay: passed", "no_tool": "Replay: not verified (the model made no tool call)", "skip": "Replay: skipped"}
    assert expected[mode] in output and "Image input: passed" in output
    assert ("Replay: passed" in output) == (mode == "replay")
    assert all(marker not in output for marker in (
        FICTIONAL_KEY, "opaque-example", "example-signature", "hidden example", "Unchanged reasoning", "原样"))
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
@pytest.mark.parametrize("failure_step", [0, 1, 2])
@pytest.mark.parametrize("kind", ["rejected", "unknown", "exception", "auth", "rate_limited"])
def test_any_check_failure_fails_and_records_estimate_for_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                               config: InstanceConfig, mode: str,
                                                               failure_step: int, kind: str) -> None:
    first = echo() if mode == "replay" else ChatResult(text="OK", cost_usd=0.01)
    failure = RuntimeError("private-error-marker") if kind == "exception" else ProviderError(kind)
    replies = [first, ChatResult(text="OK", cost_usd=0.02)]
    provider = TokenCostProvider([*replies[:failure_step], failure])
    assert not entry.check_model(provider, thinking_config(config), tmp_path, NOW, skip_replay=mode == "skip")
    levels = ["low", "medium", "high"] if mode == "skip" else ["low", "high", "medium"]
    limits = {"low": 64, "medium": 128, "high": 256}
    assert provider.thinking_calls == levels[:failure_step + 1]
    assert [call[2] for call in provider.calls] == [limits[level] for level in levels[:failure_step + 1]]
    unknown = kind in {"unknown", "exception"}
    amount = limits[levels[failure_step]] / 1000 if unknown else 0
    assert costs(tmp_path) == [*[0.01, 0.02][:failure_step], amount]
    output = capsys.readouterr().out
    assert ("Replay: failed" if mode == "replay" and failure_step == 1 else "Model check: failed") in output
    assert ("Replay: passed" in output) == (mode == "replay" and failure_step == 2)
    assert "private-error-marker" not in output


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_check_unknown_success_cost_uses_each_levels_token_limit(tmp_path: Path, config: InstanceConfig,
                                                               mode: str) -> None:
    first = echo() if mode == "replay" else ChatResult(text="OK")
    provider = TokenCostProvider([replace(first, cost_usd=None), ChatResult(text="OK"), ChatResult(text="OK")])
    assert entry.check_model(provider, thinking_config(config), tmp_path, NOW, skip_replay=mode == "skip")
    levels = ["low", "medium", "high"] if mode == "skip" else ["low", "high", "medium"]
    assert provider.thinking_calls == levels
    assert costs(tmp_path) == ([0.064, 0.128, 0.256] if mode == "skip" else [0.064, 0.256, 0.128])
    if mode == "replay":
        assert provider.calls[1][0][-2]["provider_state"] == first.provider_state
    else:
        assert provider.calls[1][0] == [{"role": "system", "content": "Reply with the single word OK."},
                                       {"role": "user", "content": "ping"}]


def test_invalid_replay_tool_fails_before_deep_call(tmp_path: Path, config: InstanceConfig,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    provider = FakeProvider([ChatResult(tool_calls=(ToolCall("bad", "other_tool"),), cost_usd=0.01)])
    assert not entry.check_model(provider, thinking_config(config), tmp_path, NOW, skip_replay=False)
    assert provider.thinking_calls == ["low"] and costs(tmp_path) == [0.01]
    assert "Replay: failed (invalid tool call)" in capsys.readouterr().out


@pytest.mark.parametrize("thinking", [False, True])
def test_cli_skip_replay_deep_failure_sets_nonzero_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      config: InstanceConfig, thinking: bool) -> None:
    selected = replace(thinking_config(config) if thinking else config, data_dir=str(tmp_path / "data"))
    provider = FakeProvider([ChatResult(text="OK", cost_usd=0.01), ProviderError("rejected")])
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    result = entry.main(["check", "--instance", str(tmp_path), "--skip-memory", "--skip-image", "--skip-platform", "--skip-replay"])
    assert result == (1 if thinking else 0)
    assert provider.thinking_calls == (["low", "medium"] if thinking else [None])
    assert costs(tmp_path / "data") == ([0.01, 0] if thinking else [0.01])


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_unconfigured_check_and_image_keep_old_signature_and_exact_output(tmp_path: Path,
                                                                         capsys: pytest.CaptureFixture[str],
                                                                         config: InstanceConfig, mode: str) -> None:
    class LegacyProvider(FakeProvider):
        def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> ChatResult:
            return super().chat(messages, tools, max_tokens)

    first = echo() if mode == "replay" else ChatResult(text="OK", cost_usd=0.01)
    replies = [first, ChatResult(text="OK", cost_usd=0.02)] if mode == "replay" else [first]
    provider = LegacyProvider([*replies, ChatResult(text="red", cost_usd=0.03)])
    assert entry.check_model(provider, config, tmp_path, NOW, skip_replay=mode == "skip")
    assert entry.check_image(provider, config, tmp_path, NOW)
    model = config.provider.get("model", "fake")
    prefix = (f"Model: protocol=fake model={model} input=0 output=0 cached=0 reasoning=0 cache_write=0 "
              "cost=")
    expected = prefix + "$0.0100 cost_source=unknown\n"
    if mode == "replay":
        expected += prefix + "$0.0200 cost_source=unknown\nReplay: passed\n"
    else:
        expected += "Replay: skipped\n" if mode == "skip" else "Replay: not verified (the model made no tool call)\n"
    expected += "Image input: passed (answer: red)\n"
    assert capsys.readouterr().out == expected
    assert provider.thinking_calls == [None] * (len(replies) + 1)
    assert costs(tmp_path) == ([0.01, 0.02, 0.03] if mode == "replay" else [0.01, 0.03])


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_two_custom_levels_each_checked_exactly_once(tmp_path: Path, config: InstanceConfig, mode: str) -> None:
    selected = replace(config, provider=provider_config({**config.provider, "max_tokens": 64, "thinking": {
        "levels": ["quick", "careful"], "max_tokens": {"quick": 96, "careful": 256}}}))
    first = echo() if mode == "replay" else ChatResult(text="OK", cost_usd=0.01)
    provider = TokenCostProvider([first, ChatResult(text="OK", cost_usd=0.02)])
    assert entry.check_model(provider, selected, tmp_path, NOW, skip_replay=mode == "skip")
    assert provider.thinking_calls == ["quick", "careful"]
    assert [call[2] for call in provider.calls] == [96, 256]
    assert not provider.script and costs(tmp_path) == [0.01, 0.02]
