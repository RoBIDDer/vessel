"""Offline regressions for signed image history, caching and token accounting."""

from __future__ import annotations

import base64
from dataclasses import asdict
from datetime import datetime
import json
from types import SimpleNamespace

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeProvider
from tests.fakes.images import PNG
from tests.fakes.openviking import OpenVikingTransport
from tests.fakes.transport import FakeTransport, response
from tests.test_providers import FICTIONAL_KEY, MESSAGES, PROTOCOLS, TOOLS, model, payload, settings
from tests.test_sessions import reply
from tests.test_thinking_sessions import think, thinking_config, tool_results
from vessel.config import InstanceConfig
from vessel.core.dream import DreamMaterial
from vessel.core.session import Limits
from vessel.memory.openviking import OpenVikingClient
from vessel.memory.ov_sessions import SessionCapture, capture_messages
from vessel.providers import build_provider
from vessel.types import ChatResult, Json, ProviderError, Scope, ToolCall, ToolResult, ToolSpec, Usage

ENCODED = base64.b64encode(PNG).decode("ascii")
OV_SETTINGS = {"url": "https://ov.example.invalid", "root_uri": "viking://user/example/resources/bot/"}


def encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def vendor_reply(protocol: str, call: ToolCall | None) -> Json:
    data = payload(protocol)
    if protocol == "openai_chat":
        message = data["choices"][0]["message"]
        message["reasoning_content"] = "Unchanged reasoning\n原样"
        message["tool_calls"] = ([{"id": call.id, "function": {
            "name": call.name, "arguments": json.dumps(call.arguments)}}] if call is not None else [])
    elif protocol == "openai_responses":
        data["output"] = [item for item in data["output"] if item["type"] != "function_call"]
        if call is not None:
            data["output"].append({"type": "function_call", "call_id": call.id,
                                   "name": call.name, "arguments": json.dumps(call.arguments)})
    elif protocol == "anthropic_messages":
        data["content"] = [item for item in data["content"] if item["type"] != "tool_use"]
        if call is not None:
            data["content"].append({"type": "tool_use", "id": call.id,
                                    "name": call.name, "input": call.arguments})
    else:
        parts = data["candidates"][0]["content"]["parts"]
        parts[:] = [part for part in parts if "functionCall" not in part]
        if call is not None:
            parts.append({"functionCall": {"id": call.id, "name": call.name, "args": call.arguments},
                          "thoughtSignature": "unchanged-example-signature"})
    return data


def assert_clean_handoffs(run: SimpleNamespace, messages: list[Json]) -> None:
    assert ENCODED not in json.dumps(messages) + json.dumps(run.engine.sessions.recorded)
    captured = capture_messages(messages)
    assert "[image d0001]" in json.dumps(captured)
    records = run.engine._captures(Scope("main"), [], "user", run.engine.sessions.recorded)
    assert ENCODED not in json.dumps([asdict(record) for record in records])
    assert "[image d0001]" in json.dumps([asdict(record) for record in records])
    DreamMaterial(run.store).append(Scope("main"), [], run.engine.sessions.recorded, NOW, "default", 0)
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    SessionCapture(client, run.store, "example", run.config.zone).sync(records, NOW)
    assert server.sessions
    archived = json.dumps(server.sessions)
    for name in ("dream_material.jsonl", "session_outbox.jsonl", "state.json"):
        archived += (run.data_dir / name).read_text(encoding="utf-8")
    assert ENCODED not in archived and '"type": "image"' not in archived


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_image_view_then_two_tool_rounds_preserves_protocol_history(
    runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, protocol: str,
) -> None:
    calls = [ToolCall("view", "drawing_view", {"id": "d0001"}),
             ToolCall("list-one", "memory_list", {"prefix": "public/"}),
             ToolCall("list-two", "memory_list", {"prefix": "public/"}), None]
    transport = FakeTransport([response(vendor_reply(protocol, call)) for call in calls])
    provider = model(monkeypatch, protocol, transport)
    run = runtime(provider=provider)
    run.engine.drawings.add(PNG, "image/png", {})
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and len(transport.calls) == 4
    assert getattr(provider, "keeps_images", False) == (protocol == "anthropic_messages")
    bodies = [transport.body(index) for index in range(4)]
    assert ENCODED in json.dumps(bodies[1])
    if protocol == "anthropic_messages":
        assert all(ENCODED in json.dumps(body) for body in bodies[1:])
        for earlier, later in zip(bodies, bodies[1:]):
            history = earlier["messages"]
            assert encoded(later["messages"][:len(history)]) == encoded(history)
            assert later["system"] == earlier["system"]
        assert "example-signature" in json.dumps(bodies[-1])
        assert all(body["cache_control"] == {"type": "ephemeral"} for body in bodies)
        assert all(body["system"][0]["cache_control"] == {"type": "ephemeral"} for body in bodies)
    else:
        assert all(ENCODED not in json.dumps(body) for body in bodies[2:])
        assert all("[image d0001 shown]" in json.dumps(body) for body in bodies[2:])
    assert "[image d0001 shown]" in json.dumps(outcome.messages)
    assert outcome.messages == run.engine.sessions.recorded[1:]
    assert_clean_handoffs(run, outcome.messages)


@pytest.mark.parametrize("keeps_images", [False, True])
@pytest.mark.parametrize("ending", ["text", "do_nothing", "rejected", "auth", "rate_limited", "provider_exception",
                                    "budget", "exhausted", "stop", "limit", "estimate_exception",
                                    "tool_exception", "settlement_exception"])
def test_every_session_exit_retires_images(
    runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, keeps_images: bool, ending: str,
) -> None:
    final: ChatResult | Exception = reply("do_nothing") if ending == "do_nothing" else ChatResult(text="done")
    if ending in {"rejected", "auth", "rate_limited"}:
        final = ProviderError(ending)
    elif ending == "provider_exception":
        final = RuntimeError("fictional-provider-failure")
    second = reply("memory_list", prefix="public/") if ending == "tool_exception" else reply("drawing_view", id="d0001")
    provider = FakeProvider([reply("drawing_view", id="d0001"), second, final])
    monkeypatch.setattr(provider, "keeps_images", keeps_images, raising=False)
    run = runtime(provider=provider)
    runner = run.engine.sessions
    run.engine.drawings.add(PNG, "image/png", {})
    limits = Limits()
    if ending == "budget":
        reserve = run.engine.budget.reserve

        def limited_reserve(pool: str, estimate: float, now: datetime) -> str | None:
            return None if len(provider.calls) >= 2 else reserve(pool, estimate, now)

        monkeypatch.setattr(run.engine.budget, "reserve", limited_reserve)
    elif ending == "exhausted":
        monkeypatch.setattr(run.engine.budget, "exhausted", lambda now: len(provider.calls) >= 2)
    elif ending == "stop":
        runner.should_stop = lambda: len(provider.calls) >= 2
    elif ending == "estimate_exception":
        def failed_estimate(messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
            if len(provider.calls) >= 2:
                raise OSError("fictional-estimate-failure")
            return 0

        monkeypatch.setattr(provider, "estimate_max_cost", failed_estimate)
    elif ending == "settlement_exception":
        settle = run.engine.budget.settle

        def failed_settle(token: str, actual: float | None, now: datetime) -> None:
            if len(provider.calls) >= 2:
                raise OSError("fictional-settlement-failure")
            settle(token, actual, now)

        monkeypatch.setattr(run.engine.budget, "settle", failed_settle)
    elif ending in {"tool_exception", "limit"}:
        core = runner._core

        def interrupted_core(call: ToolCall, scope: Scope, reminders: list[dict[str, str]], now: datetime) -> ToolResult:
            if len(provider.calls) >= 2 and ending == "tool_exception":
                raise OSError("fictional-tool-failure")
            result = core(call, scope, reminders, now)
            if len(provider.calls) >= 2:
                limits.blocked = True
            return result

        monkeypatch.setattr(runner, "_core", interrupted_core)
    if ending in {"estimate_exception", "tool_exception", "settlement_exception"}:
        with pytest.raises(OSError, match="fictional-"):
            runner.run(Scope("main"), "system", "user", [], NOW, limits, [])
        messages = runner.recorded[1:]
    else:
        outcome = runner.run(Scope("main"), "system", "user", [], NOW, limits, [])
        assert outcome.completed == (ending in {"text", "do_nothing"})
        messages = outcome.messages
        assert messages == runner.recorded[1:]
        if ending == "budget":
            assert limits.budget_blocked
    assert len(provider.calls) >= 2 and ENCODED in json.dumps(provider.calls[1][0])
    image_messages = [message["content"] for message in messages if isinstance(message.get("content"), list)]
    assert image_messages and all(content == [{"type": "text", "text": "[Drawing d0001]"},
                                             {"type": "text", "text": "[image d0001 shown]"}]
                                  for content in image_messages)
    assert_clean_handoffs(run, messages)


def test_image_policies_return_identical_messages(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    results: list[list[Json]] = []
    for keeps_images in (False, True):
        provider = FakeProvider([reply("drawing_view", id="d0001"), reply("memory_list", prefix="public/"), ChatResult()])
        monkeypatch.setattr(provider, "keeps_images", keeps_images, raising=False)
        run = runtime(provider=provider)
        if not keeps_images:
            run.engine.drawings.add(PNG, "image/png", {})
        outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
        assert outcome.completed
        results.append(outcome.messages)
    assert results[0] == results[1]


@pytest.mark.parametrize("keeps_images", [False, True])
def test_thinking_switch_notice_matches_image_policy(
    runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch, keeps_images: bool,
) -> None:
    provider = FakeProvider([reply("drawing_view", id="d0001"), think(), ChatResult()])
    monkeypatch.setattr(provider, "keeps_images", keeps_images, raising=False)
    run = runtime(settings=thinking_config(config), provider=provider)
    run.engine.drawings.add(PNG, "image/png", {})
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and provider.thinking_calls == ["low", "low", "high"]
    notice = next(item["result"]["data"] for item in tool_results(outcome.messages) if item["name"] == "set_thinking")
    expected = "Your thinking level is now high."
    if not keeps_images:
        expected += " Images you looked at earlier are no longer visible; view them again if you need them."
    assert notice == expected
    assert (ENCODED in json.dumps(provider.calls[-1][0])) == keeps_images
    if keeps_images:
        for earlier, later in zip(provider.calls, provider.calls[1:]):
            assert encoded(later[0][:len(earlier[0])]) == encoded(earlier[0])
    assert_clean_handoffs(run, outcome.messages)


@pytest.mark.parametrize("with_tools", [False, True])
def test_anthropic_caches_entire_conversation_and_system(monkeypatch: pytest.MonkeyPatch, with_tools: bool) -> None:
    transport = FakeTransport([response(payload("anthropic_messages"))])
    model(monkeypatch, "anthropic_messages", transport).chat(MESSAGES, TOOLS if with_tools else [], 64)
    body = transport.body()
    assert body["cache_control"] == {"type": "ephemeral"}
    assert body["system"] == [{"type": "text", "text": MESSAGES[0]["content"], "cache_control": {"type": "ephemeral"}}]


@pytest.mark.parametrize("details,expected", [({}, 0), (None, 0), ({"thinking_tokens": None}, 0),
                                           ({"thinking_tokens": 0}, 0), ({"thinking_tokens": 11}, 11)])
def test_anthropic_thinking_usage_is_included_in_output_cost(
    monkeypatch: pytest.MonkeyPatch, details: Json | None, expected: int,
) -> None:
    data = payload("anthropic_messages")
    data["usage"]["output_tokens_details"] = details
    result = model(monkeypatch, "anthropic_messages", FakeTransport([response(data)])).chat(MESSAGES, [], 64)
    assert result.usage == Usage(80, 30, 20, expected, 10)
    assert result.cost_source == "tokens" and result.cost_usd == pytest.approx((80 * 2 + 30 * 4 + 20 + 10 * 3) / 1e6)


@pytest.mark.parametrize("protocol,input_key,details_key", [("openai_responses", "input_tokens", "input_tokens_details"),
                                                        ("openai_chat", "prompt_tokens", "prompt_tokens_details")])
@pytest.mark.parametrize("total,written,cached,uncached", [(7260, 7257, 0, 3), (7260, 8, 7249, 3), (5, 8, 9, 0)])
@pytest.mark.parametrize("write_price", [None, 2.5])
def test_openai_cache_write_is_separate_and_billed_once(
    monkeypatch: pytest.MonkeyPatch, protocol: str, input_key: str, details_key: str,
    total: int, written: int, cached: int, uncached: int, write_price: float | None,
) -> None:
    data = payload(protocol)
    output_key = "output_tokens" if protocol == "openai_responses" else "completion_tokens"
    data["usage"] = {input_key: total, details_key: {"cache_write_tokens": written, "cached_tokens": cached}, output_key: 7}
    config = settings(protocol)
    if write_price is None:
        config["prices"].pop("cache_write_per_mtok")
    else:
        config["prices"]["cache_write_per_mtok"] = write_price
    monkeypatch.setenv("EXAMPLE_LLM_KEY", FICTIONAL_KEY)
    provider = build_provider(config, FakeTransport([response(data)]))
    result = provider.chat(MESSAGES, [], 64)
    assert result.usage == Usage(uncached, 7, cached, 0, written)
    assert result.cost_source == "tokens"
    assert result.cost_usd == pytest.approx((uncached * 2 + written * (2 if write_price is None else write_price)
                                           + cached + 7 * 4) / 1e6)


@pytest.mark.parametrize("protocol,input_key,input_details,output_key,output_details", [
    ("openai_responses", "input_tokens", "input_tokens_details", "output_tokens", "output_tokens_details"),
    ("openai_chat", "prompt_tokens", "prompt_tokens_details", "completion_tokens", "completion_tokens_details"),
])
@pytest.mark.parametrize("details", ["missing", "null", "empty", "null_fields", "missing_write", "null_write"])
def test_openai_optional_details_and_counters(
    monkeypatch: pytest.MonkeyPatch, protocol: str, input_key: str, input_details: str,
    output_key: str, output_details: str, details: str,
) -> None:
    data = payload(protocol)
    usage: Json = {input_key: 100, output_key: 30}
    cached = 0
    if details == "null":
        usage.update({input_details: None, output_details: None})
    elif details == "empty":
        usage.update({input_details: {}, output_details: {}})
    elif details == "null_fields":
        usage.update({input_details: {"cached_tokens": None, "cache_write_tokens": None},
                      output_details: {"reasoning_tokens": None}})
    elif details in {"missing_write", "null_write"}:
        cached = 20
        usage[input_details] = {"cached_tokens": cached}
        if details == "null_write":
            usage[input_details]["cache_write_tokens"] = None
    data["usage"] = usage
    result = model(monkeypatch, protocol, FakeTransport([response(data)])).chat(MESSAGES, [], 64)
    assert result.usage == Usage(100 - cached, 30, cached)
    assert result.cost_usd == pytest.approx(((100 - cached) * 2 + cached + 30 * 4) / 1e6)


@pytest.mark.parametrize("protocol", ["openai_responses", "openai_chat", "anthropic_messages"])
@pytest.mark.parametrize("usage", ["missing", None, {}])
def test_absent_usage_is_not_a_parse_error(monkeypatch: pytest.MonkeyPatch, protocol: str, usage: object) -> None:
    data = payload(protocol, usage=False)
    if usage != "missing":
        data["usage"] = usage
    result = model(monkeypatch, protocol, FakeTransport([response(data)])).chat(MESSAGES, [], 64)
    assert asdict(result.usage) == asdict(Usage())
    assert result.cost_usd is None and result.cost_source == "unknown"
