"""Both self-check thinking levels, replay alternatives, vision and maintenance costs."""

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
from tests.test_providers import FICTIONAL_KEY, settings
from tests.test_thinking_sessions import TokenCostProvider, thinking_config
from vessel.config import InstanceConfig, provider_config
from vessel.providers import build_provider
from vessel.types import ChatResult, Json, ProviderError, ToolCall, ToolSpec


def costs(directory: Path) -> list[float]:
    return [json.loads(line)["usd"] for line in (directory / "maintenance.jsonl").read_text(encoding="utf-8").splitlines()]


def echo() -> ChatResult:
    return ChatResult(tool_calls=(ToolCall("echo", "check_echo", {"text": "ok"}),), cost_usd=0.01,
                      provider_state={"protocol": "example", "data": [{"signature": "opaque-example"}]})


@pytest.mark.parametrize("protocol", ["openai_responses", "gemini"])
@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_check_switches_levels_replays_native_state_and_uses_normal_vision(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch,
                                                                        capsys: pytest.CaptureFixture[str],
                                                                        config: InstanceConfig, protocol: str,
                                                                        mode: str) -> None:
    first = check_payload(protocol, tool=mode == "replay")
    transport = FakeTransport([response(first), response(check_payload(protocol, tool=False)),
                               response(check_payload(protocol, tool=False))])
    selected = replace(config, provider=provider_config({**settings(protocol), "max_tokens": 64,
        "thinking": {"normal": "low", "deep": "high", "deep_max_tokens": 256}}))
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(selected.provider, transport)
    monkeypatch.setattr(entry, "build_provider", lambda config: provider)
    assert entry.check_instance(selected, tmp_path, skip_model=False, skip_memory=True,
                                skip_platform=True, skip_replay=mode == "skip") == 0
    assert len(transport.calls) == 3 and not transport.responses
    bodies = [transport.body(index) for index in range(3)]
    if protocol == "openai_responses":
        assert [body["reasoning"] for body in bodies] == [{"effort": "low"}, {"effort": "high"}, {"effort": "low"}]
        assert [body["max_output_tokens"] for body in bodies] == [64, 256, 64]
        if mode == "replay":
            assert bodies[1]["input"][1:-1] == first["output"]
            assert bodies[1]["input"][-1]["call_id"] == "c1"
        else:
            assert bodies[1]["input"] == [{"role": "user", "content": "ping"}]
        assert bodies[2]["input"][0]["content"][-1]["type"] == "input_image"
    else:
        assert [body["generationConfig"] for body in bodies] == [
            {"maxOutputTokens": tokens, "thinkingConfig": {"thinkingLevel": level}}
            for level, tokens in (("low", 64), ("high", 256), ("low", 64))]
        if mode == "replay":
            assert bodies[1]["contents"][1]["parts"] == first["candidates"][0]["content"]["parts"]
            assert bodies[1]["contents"][-1]["parts"][0]["functionResponse"]["id"] == "c1"
        else:
            assert bodies[1]["contents"] == [{"role": "user", "parts": [{"text": "ping"}]}]
        assert "inline_data" in bodies[2]["contents"][0]["parts"][-1]
    assert ("tools" in bodies[0]) == (mode != "skip")
    assert ("tools" in bodies[1]) == (mode == "replay") and "tools" not in bodies[2]
    assert costs(tmp_path) == [0.01 if mode == "replay" else 0.02, 0.02, 0.02]
    output = capsys.readouterr().out
    model_lines = [line for line in output.splitlines() if line.startswith("Model:")]
    assert len(model_lines) == 2 and "thinking=low" in model_lines[0] and "thinking=high" in model_lines[1]
    expected = {"replay": "Replay: passed", "no_tool": "Replay: not verified (the model made no tool call)", "skip": "Replay: skipped"}
    assert expected[mode] in output and "Image input: passed" in output
    assert ("Replay: passed" in output) == (mode == "replay")
    assert all(marker not in output for marker in (FICTIONAL_KEY, "opaque-example", "example-signature", "hidden example"))
    assert not (tmp_path / "state.json").exists()


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
@pytest.mark.parametrize("failure_step", [0, 1])
@pytest.mark.parametrize("kind", ["rejected", "unknown", "exception", "auth", "rate_limited"])
def test_any_check_failure_fails_and_records_estimate_for_unknown(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                               config: InstanceConfig, mode: str,
                                                               failure_step: int, kind: str) -> None:
    first = echo() if mode == "replay" else ChatResult(text="OK", cost_usd=0.01)
    failure = RuntimeError("private-error-marker") if kind == "exception" else ProviderError(kind)
    provider = TokenCostProvider(([first] if failure_step else []) + [failure])
    assert not entry.check_model(provider, thinking_config(config), tmp_path, NOW, skip_replay=mode == "skip")
    assert provider.thinking_calls == (["low", "high"] if failure_step else ["low"])
    assert [call[2] for call in provider.calls] == ([64, 256] if failure_step else [64])
    unknown = kind in {"unknown", "exception"}
    amount = (0.256 if failure_step else 0.064) if unknown else 0
    assert costs(tmp_path) == ([0.01] if failure_step else []) + [amount]
    output = capsys.readouterr().out
    assert ("Replay: failed" if failure_step else "Model check: failed") in output
    assert "Replay: passed" not in output and "private-error-marker" not in output


@pytest.mark.parametrize("mode", ["replay", "no_tool", "skip"])
def test_check_unknown_success_cost_uses_each_levels_token_limit(tmp_path: Path, config: InstanceConfig,
                                                               mode: str) -> None:
    first = echo() if mode == "replay" else ChatResult(text="OK")
    provider = TokenCostProvider([replace(first, cost_usd=None), ChatResult(text="OK")])
    assert entry.check_model(provider, thinking_config(config), tmp_path, NOW, skip_replay=mode == "skip")
    assert provider.thinking_calls == ["low", "high"] and costs(tmp_path) == [0.064, 0.256]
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
    assert provider.thinking_calls == (["low", "high"] if thinking else [None])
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
