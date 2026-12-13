"""Thinking request fields, exact default bodies and native replay through a switch."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeProvider
from tests.fakes.transport import FakeTransport, response
from tests.test_check import check_payload
from tests.test_providers import FICTIONAL_KEY, MESSAGES, TOOLS, model, payload, settings
from vessel.config import InstanceConfig, provider_config
from vessel.core.session import Limits
from vessel.providers import build_provider
from vessel.types import ChatResult, Scope


@pytest.mark.parametrize("protocol", ["openai_responses", "gemini"])
@pytest.mark.parametrize("with_tools", [False, True])
def test_default_request_bytes_unchanged_and_thinking_field_location(monkeypatch: pytest.MonkeyPatch,
                                                                   protocol: str, with_tools: bool) -> None:
    transport = FakeTransport([response(payload(protocol)) for _ in range(4)])
    provider = model(monkeypatch, protocol, transport)
    tools = TOOLS if with_tools else []
    provider.chat(MESSAGES, tools, 64)
    provider.chat(MESSAGES, tools, 64, thinking=None)
    provider.chat(MESSAGES, tools, 64, thinking="low")
    provider.chat(MESSAGES, tools, 256, thinking="high")
    if protocol == "openai_responses":
        expected = {"model": "some-model", "instructions": "stable instructions", "input": [MESSAGES[1]],
                    "max_output_tokens": 64, "store": False, "include": ["reasoning.encrypted_content"]}
        if tools:
            expected["tools"] = [{"type": "function", "name": TOOLS[0].name, "description": TOOLS[0].description,
                                  "parameters": TOOLS[0].parameters}]
    else:
        expected = {"systemInstruction": {"parts": [{"text": "stable instructions"}]},
                    "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                    "generationConfig": {"maxOutputTokens": 64}}
        if tools:
            expected["tools"] = [{"functionDeclarations": [{"name": TOOLS[0].name, "description": TOOLS[0].description,
                "parameters": {"type": "object", "properties": {"nested": {"type": "object"},
                    "items": {"type": "array", "items": {"type": "object"}}}}}]}]
    baseline = json.dumps(expected, ensure_ascii=False).encode("utf-8")
    assert transport.calls[0][3] == transport.calls[1][3] == baseline
    for index, (level, tokens) in enumerate((("low", 64), ("high", 256)), start=2):
        body = transport.body(index)
        if protocol == "openai_responses":
            assert body.pop("reasoning") == {"effort": level}
            body["max_output_tokens"] = 64
            assert transport.body(index)["max_output_tokens"] == tokens
        else:
            assert body["generationConfig"].pop("thinkingConfig") == {"thinkingLevel": level}
            assert body["generationConfig"]["maxOutputTokens"] == tokens
            body["generationConfig"]["maxOutputTokens"] = 64
        assert body == expected


@pytest.mark.parametrize("protocol", ["openai_chat", "anthropic_messages"])
def test_unsupported_thinking_rejected_before_request(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    transport = FakeTransport([response(payload(protocol)), response(payload(protocol))])
    provider = model(monkeypatch, protocol, transport)
    provider.chat(MESSAGES, TOOLS, 64)
    provider.chat(MESSAGES, TOOLS, 64, thinking=None)
    assert transport.calls[0][3] == transport.calls[1][3]
    with pytest.raises(ValueError, match="unsupported"):
        provider.chat(MESSAGES, TOOLS, 64, thinking="high")
    assert len(transport.calls) == 2


def test_fake_records_thinking_separately_without_changing_calls() -> None:
    provider = FakeProvider([ChatResult(), RuntimeError("example failure")])
    provider.chat(MESSAGES, TOOLS, 64)
    with pytest.raises(RuntimeError):
        provider.chat(MESSAGES, TOOLS, 256, thinking="high")
    assert provider.thinking_calls == [None, "high"]
    assert provider.calls == [(MESSAGES, TOOLS, 64), (MESSAGES, TOOLS, 256)]


@pytest.mark.parametrize("protocol", ["openai_responses", "gemini"])
def test_session_switch_replays_native_reasoning_in_real_protocol(runtime: RuntimeFactory, config: InstanceConfig,
                                                                 monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    first = payload(protocol)
    if protocol == "openai_responses":
        first["output"][-1].update(name="set_thinking", arguments='{"level": "high", "reason": "Interesting example"}')
        native = first["output"]
    else:
        native = first["candidates"][0]["content"]["parts"]
        native[-1]["functionCall"].update(name="set_thinking", args={"level": "high", "reason": "Interesting example"})
    transport = FakeTransport([response(first), response(check_payload(protocol, tool=False))])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    selected = replace(config, provider=provider_config({**settings(protocol), "max_tokens": 64,
        "thinking": {"levels": ["low", "medium", "high"], "max_tokens": {"high": 256}}}))
    provider = build_provider(selected.provider, transport)
    run = runtime(settings=selected, provider=provider)
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and len(transport.calls) == 2 and not transport.responses
    assert outcome.messages[1]["provider_state"] == {"protocol": protocol, "data": native}
    first_body, second_body = transport.body(0), transport.body(1)
    if protocol == "openai_responses":
        assert first_body["reasoning"] == {"effort": "low"}
        assert second_body["reasoning"] == {"effort": "high"} and second_body["max_output_tokens"] == 256
        assert second_body["input"][1:-1] == native
        tool = second_body["input"][-1]
        assert tool["call_id"] == "c1" and not json.loads(tool["output"])["error"]
    else:
        assert first_body["generationConfig"] == {"maxOutputTokens": 64, "thinkingConfig": {"thinkingLevel": "low"}}
        assert second_body["generationConfig"] == {"maxOutputTokens": 256, "thinkingConfig": {"thinkingLevel": "high"}}
        assert second_body["contents"][1]["parts"] == native
        tool = second_body["contents"][-1]["parts"][0]["functionResponse"]
        assert tool["id"] == "c1" and not json.loads(tool["response"]["result"])["error"]
