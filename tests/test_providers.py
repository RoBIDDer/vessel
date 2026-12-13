from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json

import pytest

from tests.fakes import FakeProvider
from tests.fakes.transport import FakeTransport, response
from tests.conftest import NOW
from vessel.config import provider_config
from vessel.http import HttpResponse, TransportError
from vessel.interfaces import Provider
from vessel.providers import VENDOR_PROTOCOLS, build_provider
from vessel.providers import base
from vessel.types import Json, ProviderError, ToolSpec

PROTOCOLS = ["openai_chat", "openai_responses", "anthropic_messages", "gemini"]
MESSAGES = [{"role": "system", "content": "stable instructions"}, {"role": "user", "content": "hello"}]
TOOLS = [ToolSpec("example_tool", "Example tool", {"type": "object", "properties": {
    "nested": {"type": "object", "additionalProperties": False},
    "items": {"type": "array", "items": {"type": "object", "additionalProperties": False}}}, "additionalProperties": False})]
FICTIONAL_KEY = "fictional-special-key-marker"


def settings(protocol: str, vendor: str = "other") -> Json:
    return provider_config({"vendor": vendor, "protocol": protocol, "base_url": "https://llm.example.invalid/v1",
                            "model": "some-model", "api_key_env": "EXAMPLE_LLM_KEY",
                            "prices": {"in_per_mtok": 2, "out_per_mtok": 4, "cached_per_mtok": 1, "cache_write_per_mtok": 3}})


def payload(protocol: str, args: object = '{"value": 1}', *, usage: bool = True) -> Json:
    if protocol == "openai_chat":
        data = {"choices": [{"message": {"content": "OK", "tool_calls": [{"id": "c1", "function": {
            "name": "example_tool", "arguments": args}}]}}]}
        counters = {"prompt_tokens": 100, "completion_tokens": 30, "prompt_tokens_details": {"cached_tokens": 20},
                    "completion_tokens_details": {"reasoning_tokens": 5}}
    elif protocol == "openai_responses":
        data = {"status": "incomplete", "output": [{"type": "reasoning", "encrypted_content": "opaque-example"},
                {"type": "message", "content": [{"type": "output_text", "text": "OK"}]},
                {"type": "function_call", "call_id": "c1", "name": "example_tool", "arguments": args}]}
        counters = {"input_tokens": 100, "output_tokens": 30, "input_tokens_details": {"cached_tokens": 20},
                    "output_tokens_details": {"reasoning_tokens": 5}}
    elif protocol == "anthropic_messages":
        data = {"content": [{"type": "thinking", "thinking": "example thought", "signature": "example-signature"},
                           {"type": "text", "text": "OK"}, {"type": "tool_use", "id": "c1", "name": "example_tool",
                            "input": {"value": 1} if args == '{"value": 1}' else args}]}
        counters = {"input_tokens": 80, "output_tokens": 30, "cache_read_input_tokens": 20, "cache_creation_input_tokens": 10}
    else:
        data = {"candidates": [{"content": {"parts": [{"thought": True, "text": "hidden example"}, {"text": "OK"},
                {"functionCall": {"id": "c1", "name": "example_tool", "args": {"value": 1} if args == '{"value": 1}' else args},
                 "thoughtSignature": "example-signature"}]}}]}
        counters = {"promptTokenCount": 100, "cachedContentTokenCount": 20, "candidatesTokenCount": 25, "thoughtsTokenCount": 5}
    if usage:
        data["usageMetadata" if protocol == "gemini" else "usage"] = counters
    return data


def model(monkeypatch: pytest.MonkeyPatch, protocol: str, transport: FakeTransport) -> Provider:
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    return build_provider(settings(protocol), transport)


@pytest.mark.parametrize("vendor,expected", [*VENDOR_PROTOCOLS.items(), ("other", "openai_chat"), ("openrouter", "openai_chat")])
def test_vendor_selection_and_override(monkeypatch: pytest.MonkeyPatch, vendor: str, expected: str) -> None:
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    config = settings("openai_chat", vendor)
    del config["protocol"]
    assert build_provider(config, FakeTransport([])).protocol == expected
    config["protocol"] = "gemini"
    assert build_provider(config, FakeTransport([])).protocol == "gemini"
    assert isinstance(build_provider({"vendor": "fake"}), FakeProvider)


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_requests_parsing_billing_and_full_reservation(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    transport = FakeTransport([response(payload(protocol))])
    provider = model(monkeypatch, protocol, transport)
    result = provider.chat(MESSAGES, TOOLS, 64)
    method, url, headers, _, timeout = transport.calls[0]
    suffix = {"openai_chat": "/chat/completions", "openai_responses": "/responses",
              "anthropic_messages": "/messages", "gemini": "/models/some-model:generateContent"}[protocol]
    assert method == "POST" and url == "https://llm.example.invalid/v1" + suffix and timeout == 60
    assert headers["Content-Type"] == "application/json"
    if protocol == "anthropic_messages":
        assert headers["x-api-key"] == FICTIONAL_KEY and headers["anthropic-version"] == "2023-06-01"
    elif protocol == "gemini":
        assert headers["x-goog-api-key"] == FICTIONAL_KEY
    else:
        assert headers["Authorization"] == "Bearer " + FICTIONAL_KEY
    body = transport.body()
    if protocol == "openai_chat":
        assert body["messages"] == MESSAGES and body["max_tokens"] == 64
        assert body["tools"][0]["function"]["parameters"] == TOOLS[0].parameters
    elif protocol == "openai_responses":
        assert body["instructions"] == MESSAGES[0]["content"] and body["input"] == [MESSAGES[1]]
        assert body["store"] is False and body["include"] == ["reasoning.encrypted_content"]
        assert "previous_response_id" not in body and body["max_output_tokens"] == 64
        assert body["tools"][0]["parameters"] == TOOLS[0].parameters and "function" not in body["tools"][0]
    elif protocol == "anthropic_messages":
        assert body["cache_control"] == {"type": "ephemeral"}
        assert body["system"] == [{"type": "text", "text": MESSAGES[0]["content"], "cache_control": {"type": "ephemeral"}}]
        assert body["tools"][0]["input_schema"] == TOOLS[0].parameters and body["max_tokens"] == 64
    else:
        assert body["systemInstruction"] == {"parts": [{"text": MESSAGES[0]["content"]}]}
        assert body["generationConfig"] == {"maxOutputTokens": 64}
        assert "additionalProperties" not in json.dumps(body["tools"])
        assert "additionalProperties" in json.dumps(TOOLS[0].parameters)
    assert result.text == "OK" and result.tool_calls[0].id == "c1"
    assert result.tool_calls[0].arguments == {"value": 1}
    assert result.usage.input_tokens == 80 and result.usage.cached_tokens == 20 and result.usage.output_tokens == 30
    assert result.usage.reasoning_tokens == (0 if protocol == "anthropic_messages" else 5)
    assert result.usage.cache_write_tokens == (10 if protocol == "anthropic_messages" else 0)
    assert result.cost_source == "tokens"
    assert result.cost_usd == pytest.approx((160 + 20 + 120 + (30 if protocol == "anthropic_messages" else 0)) / 1e6)
    count = len(json.dumps({"messages": MESSAGES, "tools": [asdict(tool) for tool in TOOLS]}, ensure_ascii=False).encode("utf-8")) + 64 * 4
    assert provider.estimate_max_cost(MESSAGES, TOOLS, 64) == pytest.approx((count * 2 + 64 * 4) / 1e6)


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("costs,expected", [({"cost": 0.07}, 0.07), ({"cost_in_usd_ticks": 2000000, "cost": 0.07}, 0.0002)])
def test_vendor_cost_precedence(monkeypatch: pytest.MonkeyPatch, protocol: str, costs: Json, expected: float) -> None:
    data = payload(protocol)
    data["usageMetadata" if protocol == "gemini" else "usage"].update(costs)
    result = model(monkeypatch, protocol, FakeTransport([response(data)])).chat(MESSAGES, [], 16)
    assert result.cost_usd == expected and result.cost_source == "vendor"


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_missing_usage_and_bad_arguments(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    result = model(monkeypatch, protocol, FakeTransport([response(payload(protocol, "[bad", usage=False))])).chat(MESSAGES, [], 16)
    assert result.cost_usd is None and result.cost_source == "unknown"
    assert result.tool_calls[0].arguments == "[bad"


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_text_only_reply_and_omitted_tools(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    data = payload(protocol)
    if protocol == "openai_chat":
        del data["choices"][0]["message"]["tool_calls"]
    elif protocol == "openai_responses":
        data["output"] = [item for item in data["output"] if item["type"] != "function_call"]
    elif protocol == "anthropic_messages":
        data["content"] = [item for item in data["content"] if item["type"] != "tool_use"]
    else:
        parts = data["candidates"][0]["content"]["parts"]
        parts[:] = [part for part in parts if "functionCall" not in part]
    transport = FakeTransport([response(data)])
    result = model(monkeypatch, protocol, transport).chat(MESSAGES, [], 16)
    assert result.text == "OK" and not result.tool_calls and "tools" not in transport.body()


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_non_object_json_arguments_keep_original_string(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    result = model(monkeypatch, protocol, FakeTransport([response(payload(protocol, "[]"))])).chat(MESSAGES, [], 16)
    assert result.tool_calls[0].arguments == "[]"


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("matching", [True, False])
def test_native_replay_and_tool_results(monkeypatch: pytest.MonkeyPatch, protocol: str, matching: bool) -> None:
    data = payload(protocol)
    transport = FakeTransport([response(data), response(data)])
    provider = model(monkeypatch, protocol, transport)
    first = provider.chat(MESSAGES, TOOLS, 64)
    state = first.provider_state if matching else {"protocol": "different", "data": [{"private-marker": True}]}
    assistant = {"role": "assistant", "content": first.text, "tool_calls": [asdict(call) for call in first.tool_calls], "provider_state": state}
    messages = [*MESSAGES, assistant, {"role": "tool", "tool_call_id": "c1", "name": "example_tool", "content": "result-one"},
                {"role": "tool", "tool_call_id": "c2", "name": "example_tool", "content": "result-two"}]
    provider.chat(messages, TOOLS, 64)
    body = transport.body()
    assert "private-marker" not in json.dumps(body)
    if protocol == "openai_chat":
        assert first.provider_state is None
        assert body["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"value": 1}'
        assert body["messages"][-1] == {"role": "tool", "tool_call_id": "c2", "content": "result-two"}
    elif protocol == "openai_responses":
        if matching:
            assert body["input"][1:4] == data["output"]
        else:
            assert body["input"][1] == {"role": "assistant", "content": "OK"}
            assert body["input"][2]["type"] == "function_call"
        assert body["input"][-1] == {"type": "function_call_output", "call_id": "c2", "output": "result-two"}
    elif protocol == "anthropic_messages":
        if matching:
            assert body["messages"][1]["content"] == data["content"]
        else:
            assert body["messages"][1]["content"][1]["input"] == {"value": 1}
        assert len(body["messages"][-1]["content"]) == 2 and body["messages"][-1]["role"] == "user"
    else:
        if matching:
            assert body["contents"][1]["parts"] == data["candidates"][0]["content"]["parts"]
            assert body["contents"][-1]["parts"][0]["functionResponse"]["id"] == "c1"
        assert len(body["contents"][-1]["parts"]) == 2 and body["contents"][-1]["role"] == "user"


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("status,kind", [(301, "rejected"), (302, "rejected"), (303, "rejected"),
    (307, "rejected"), (308, "rejected"), (429, "rate_limited"), (401, "auth"), (402, "auth"), (403, "auth"), (500, "rejected")])
def test_http_error_mapping_without_secret(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
                                         protocol: str, status: int, kind: str) -> None:
    transport = FakeTransport([response({"error": FICTIONAL_KEY}, status)])
    with pytest.raises(ProviderError) as error:
        model(monkeypatch, protocol, transport).chat(MESSAGES, [], 16)
    assert error.value.kind == kind and FICTIONAL_KEY not in str(error.value) + caplog.text
    assert len(transport.calls) == 1


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("failure", [TransportError(FICTIONAL_KEY), HttpResponse(200, {}, b"not JSON")])
def test_unknown_response_errors(monkeypatch: pytest.MonkeyPatch, protocol: str, failure: object) -> None:
    with pytest.raises(ProviderError) as error:
        model(monkeypatch, protocol, FakeTransport([failure])).chat(MESSAGES, [], 16)
    assert error.value.kind == "unknown" and FICTIONAL_KEY not in str(error.value)


@pytest.mark.parametrize("header,seconds", [("90", 90), (None, 1800), ("invalid", 1800)])
def test_retry_after_seconds_and_default(monkeypatch: pytest.MonkeyPatch, header: str | None, seconds: int) -> None:
    headers = {"Retry-After": header} if header else {}
    before = datetime.now(timezone.utc)
    with pytest.raises(ProviderError) as error:
        model(monkeypatch, "openai_chat", FakeTransport([response({}, 429, headers)])).chat(MESSAGES, [], 16)
    assert before + timedelta(seconds=seconds) <= error.value.until <= datetime.now(timezone.utc) + timedelta(seconds=seconds)


@pytest.mark.parametrize("header,seconds", [("86401", 86400), ("1e300", 86400),
    (format_datetime(NOW + timedelta(days=10)), 86400), (format_datetime(NOW + timedelta(hours=2)), 7200),
    ("nan", 1800), ("inf", 1800), ("-1", 1800)])
def test_retry_after_cap_and_invalid_values(monkeypatch: pytest.MonkeyPatch, header: str, seconds: int) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return NOW

    monkeypatch.setattr(base, "datetime", FixedDateTime)
    with pytest.raises(ProviderError) as error:
        model(monkeypatch, "openai_chat", FakeTransport([response({}, 429, {"Retry-After": header})])).chat(MESSAGES, [], 16)
    assert error.value.until == NOW + timedelta(seconds=seconds)


def test_gemini_generated_ids_are_unique_across_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    data = payload("gemini")
    del data["candidates"][0]["content"]["parts"][2]["functionCall"]["id"]
    data["candidates"][0]["content"]["parts"].append({"functionCall": {"name": "example_tool", "args": {"value": 2}}})
    transport = FakeTransport([response(data), response(data)])
    provider = model(monkeypatch, "gemini", transport)
    result = provider.chat(MESSAGES, [], 16)
    second = provider.chat([*MESSAGES, {"role": "assistant", "content": result.text,
        "tool_calls": [asdict(call) for call in result.tool_calls], "provider_state": result.provider_state},
        *({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": "result"} for call in result.tool_calls)], [], 16)
    ids = [call.id for reply in (result, second) for call in reply.tool_calls]
    assert len(set(ids)) == 4
    assert all(identity.startswith("gemini-") and len(identity) == 39 for identity in ids)
    assert all("id" not in part["functionResponse"] for part in transport.body()["contents"][-1]["parts"])
    assert all("id" not in part["functionCall"] for part in data["candidates"][0]["content"]["parts"] if "functionCall" in part)


def test_provider_error_is_shared_with_neutral_types() -> None:
    assert base.ProviderError is ProviderError
    error = ProviderError("rate_limited", NOW)
    assert error.kind == "rate_limited" and error.until == NOW
    assert str(error) == "Provider rate limited"
