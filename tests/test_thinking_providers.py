"""Thinking request fields, exact default bodies and native replay through a switch."""

from __future__ import annotations

from dataclasses import replace
import json

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeProvider
from tests.fakes.images import PNG
from tests.fakes.transport import FakeTransport, response
from tests.test_check import check_payload
from tests.test_m15 import ENCODED, assert_clean_handoffs, encoded, vendor_reply
from tests.test_providers import FICTIONAL_KEY, MESSAGES, PROTOCOLS, TOOLS, model, payload, settings
from vessel.config import InstanceConfig, provider_config
from vessel.core.session import Limits
from vessel.providers import build_provider
from vessel.types import ChatResult, Scope, ToolCall


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("with_tools", [False, True])
@pytest.mark.parametrize("levels", [("low", "high"), ("minimal", "xhigh")])
def test_default_request_bytes_unchanged_and_thinking_field_location(monkeypatch: pytest.MonkeyPatch,
                                                                   protocol: str, with_tools: bool,
                                                                   levels: tuple[str, str]) -> None:
    transport = FakeTransport([response(payload(protocol)) for _ in range(4)])
    provider = model(monkeypatch, protocol, transport)
    tools = TOOLS if with_tools else []
    provider.chat(MESSAGES, tools, 64)
    provider.chat(MESSAGES, tools, 64, thinking=None)
    provider.chat(MESSAGES, tools, 64, thinking=levels[0])
    provider.chat(MESSAGES, tools, 256, thinking=levels[1])
    if protocol == "openai_responses":
        expected = {"model": "some-model", "instructions": "stable instructions", "input": [MESSAGES[1]],
                    "max_output_tokens": 64, "store": False, "include": ["reasoning.encrypted_content"]}
        if tools:
            expected["tools"] = [{"type": "function", "name": TOOLS[0].name, "description": TOOLS[0].description,
                                  "parameters": TOOLS[0].parameters}]
    elif protocol == "gemini":
        expected = {"systemInstruction": {"parts": [{"text": "stable instructions"}]},
                    "contents": [{"role": "user", "parts": [{"text": "hello"}]}],
                    "generationConfig": {"maxOutputTokens": 64}}
        if tools:
            expected["tools"] = [{"functionDeclarations": [{"name": TOOLS[0].name, "description": TOOLS[0].description,
                "parameters": {"type": "object", "properties": {"nested": {"type": "object"},
                    "items": {"type": "array", "items": {"type": "object"}}}}}]}]
    elif protocol == "anthropic_messages":
        expected = {"model": "some-model", "max_tokens": 64,
                    "system": [{"type": "text", "text": "stable instructions", "cache_control": {"type": "ephemeral"}}],
                    "messages": [MESSAGES[1]], "cache_control": {"type": "ephemeral"}}
        if tools:
            expected["tools"] = [{"name": TOOLS[0].name, "description": TOOLS[0].description,
                                  "input_schema": TOOLS[0].parameters}]
    else:
        expected = {"model": "some-model", "messages": MESSAGES, "max_tokens": 64}
        if tools:
            expected["tools"] = [{"type": "function", "function": {"name": TOOLS[0].name,
                "description": TOOLS[0].description, "parameters": TOOLS[0].parameters}}]
    baseline = json.dumps(expected, ensure_ascii=False).encode("utf-8")
    assert transport.calls[0][3] == transport.calls[1][3] == baseline
    for index, (level, tokens) in enumerate(zip(levels, (64, 256)), start=2):
        body = transport.body(index)
        if protocol == "openai_responses":
            assert body.pop("reasoning") == {"effort": level}
            body["max_output_tokens"] = 64
            assert transport.body(index)["max_output_tokens"] == tokens
        elif protocol == "gemini":
            assert body["generationConfig"].pop("thinkingConfig") == {"thinkingLevel": level}
            assert body["generationConfig"]["maxOutputTokens"] == tokens
            body["generationConfig"]["maxOutputTokens"] = 64
        else:
            if protocol == "anthropic_messages":
                assert body.pop("output_config") == {"effort": level}
            else:
                assert body.pop("reasoning_effort") == level
            assert body["max_tokens"] == tokens
            body["max_tokens"] = 64
        assert body == expected
    assert not transport.responses


def test_fake_records_thinking_separately_without_changing_calls() -> None:
    provider = FakeProvider([ChatResult(), RuntimeError("example failure")])
    provider.chat(MESSAGES, TOOLS, 64)
    with pytest.raises(RuntimeError):
        provider.chat(MESSAGES, TOOLS, 256, thinking="high")
    assert provider.thinking_calls == [None, "high"]
    assert provider.calls == [(MESSAGES, TOOLS, 64), (MESSAGES, TOOLS, 256)]


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_session_switch_replays_native_reasoning_in_real_protocol(runtime: RuntimeFactory, config: InstanceConfig,
                                                                 monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    first = payload(protocol)
    if protocol == "openai_responses":
        first["output"][-1].update(name="set_thinking", arguments='{"level": "high", "reason": "Interesting example"}')
        native = first["output"]
    elif protocol == "gemini":
        native = first["candidates"][0]["content"]["parts"]
        native[-1]["functionCall"].update(name="set_thinking", args={"level": "high", "reason": "Interesting example"})
    elif protocol == "anthropic_messages":
        native = first["content"]
        native[-1].update(name="set_thinking", input={"level": "high", "reason": "Interesting example"})
    else:
        message = first["choices"][0]["message"]
        native = {"reasoning_content": "Unchanged reasoning\n原样"}
        message.update(native)
        message["tool_calls"][0]["function"].update(
            name="set_thinking", arguments='{"level": "high", "reason": "Interesting example"}')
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
    elif protocol == "gemini":
        assert first_body["generationConfig"] == {"maxOutputTokens": 64, "thinkingConfig": {"thinkingLevel": "low"}}
        assert second_body["generationConfig"] == {"maxOutputTokens": 256, "thinkingConfig": {"thinkingLevel": "high"}}
        assert second_body["contents"][1]["parts"] == native
        tool = second_body["contents"][-1]["parts"][0]["functionResponse"]
        assert tool["id"] == "c1" and not json.loads(tool["response"]["result"])["error"]
    elif protocol == "anthropic_messages":
        assert first_body["output_config"] == {"effort": "low"} and first_body["max_tokens"] == 64
        assert second_body["output_config"] == {"effort": "high"} and second_body["max_tokens"] == 256
        replayed = second_body["messages"][1]["content"]
        assert encoded(replayed) == encoded(native)
        assert replayed[0]["signature"] == "example-signature"
        tool = second_body["messages"][-1]["content"][0]
        assert tool["tool_use_id"] == "c1" and not json.loads(tool["content"])["error"]
        assert "thinking" not in first_body and "thinking" not in second_body
    else:
        assert first_body["reasoning_effort"] == "low" and first_body["max_tokens"] == 64
        assert second_body["reasoning_effort"] == "high" and second_body["max_tokens"] == 256
        replayed = second_body["messages"][2]
        assert replayed["reasoning_content"].encode("utf-8") == native["reasoning_content"].encode("utf-8")
        assert replayed["tool_calls"] == [{"id": "c1", "type": "function",
            "function": first["choices"][0]["message"]["tool_calls"][0]["function"]}]
        tool = second_body["messages"][-1]
        assert tool["tool_call_id"] == "c1" and not json.loads(tool["content"])["error"]


def test_anthropic_image_history_survives_thinking_changes(
    runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = [ToolCall("view", "drawing_view", {"id": "d0001"}),
             ToolCall("raise", "set_thinking", {"level": "high", "reason": "Inspect this example"}),
             ToolCall("lower", "set_thinking", {"level": "low", "reason": "Ready to answer"}), None]
    replies = [vendor_reply("anthropic_messages", call) for call in calls]
    transport = FakeTransport([response(reply) for reply in replies])
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    selected = replace(config, provider=provider_config({**settings("anthropic_messages", "anthropic"),
        "max_tokens": 64, "thinking": {"levels": ["low", "high"], "max_tokens": {"high": 256}}}))
    run = runtime(settings=selected, provider=build_provider(selected.provider, transport))
    run.engine.drawings.add(PNG, "image/png", {})
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and len(transport.calls) == 4 and not transport.responses
    bodies = [transport.body(index) for index in range(4)]
    assert [body["output_config"] for body in bodies] == [
        {"effort": level} for level in ("low", "low", "high", "low")]
    assert [body["max_tokens"] for body in bodies] == [64, 64, 256, 64]
    assert all("thinking" not in body for body in bodies)
    assert all(ENCODED in json.dumps(body) for body in bodies[1:])
    for earlier, later in zip(bodies, bodies[1:]):
        history = earlier["messages"]
        assert encoded(later["messages"][:len(history)]) == encoded(history)
        assert encoded(later["system"]) == encoded(earlier["system"])
    replayed = [message["content"] for message in bodies[-1]["messages"] if message["role"] == "assistant"]
    assert encoded(replayed) == encoded([reply["content"] for reply in replies[:-1]])
    assert all(blocks[0]["signature"] == "example-signature" for blocks in replayed)
    switches = [message for message in outcome.messages if message.get("name") == "set_thinking"]
    assert [json.loads(message["content"])["data"] for message in switches] == [
        "Your thinking level is now high.", "Your thinking level is now low."]
    assert_clean_handoffs(run, outcome.messages)
