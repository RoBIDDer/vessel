"""wake behavior and DeepSeek reasoning/cache compatibility, entirely offline."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import timedelta
import json
import logging
import tomllib

import pytest
import yaml

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes import FakeProvider
from tests.fakes.transport import FakeTransport, response
from tests.test_config import sample
from tests.test_providers import MESSAGES, TOOLS, model, payload
from tests.test_sessions import reply, sessions
from vessel import __version__
from vessel.config import ConfigError, InstanceConfig, load_config
from vessel.types import BackoffSignal, ChatResult, Json, Scope, ToolSpec


@pytest.mark.parametrize("key", ["max_tool_calls", "max_actions", "max_conversation_sessions"])
def test_removed_heartbeat_keys_are_unknown(key: str) -> None:
    data = sample()
    data["heartbeat"][key] = 100
    with pytest.raises(ConfigError, match="Unknown configuration key in heartbeat"):
        load_config(text=yaml.safe_dump(data))
    assert key not in asdict(load_config(text=yaml.safe_dump(sample())).heartbeat)


def test_tool_loop_and_actions_continue_across_many_turns(runtime: RuntimeFactory) -> None:
    script = [reply("x_post", text=f"example {i}") for i in range(36)]
    run = runtime(script=[*script, ChatResult(text="finished")])
    limits = run.engine.run(NOW)
    assert limits.main_completed and not limits.blocked
    assert limits.tool_calls == limits.actions == limits.sent == 36
    assert len(run.provider.calls) == 37 and len(run.adapter.executed) == 36


@pytest.mark.parametrize("ending", ["text", "do_nothing"])
def test_model_ends_session_before_remaining_script(runtime: RuntimeFactory, ending: str) -> None:
    final = ChatResult(text="finished") if ending == "text" else reply("do_nothing")
    run = runtime(script=[reply("memory_list", prefix="public/"), final, reply("x_post", text="later")])
    assert run.engine.run(NOW).main_completed
    assert len(run.provider.calls) == 2 and not run.adapter.executed


def test_repeated_calls_stop_when_full_model_reservation_no_longer_fits(runtime: RuntimeFactory,
                                                                      config: InstanceConfig) -> None:
    provider = FakeProvider([replace(reply("memory_list", prefix="public/"), cost_usd=0.2)] * 40, estimate=0.2)
    run = runtime(settings=replace(config, usd_per_month=0.5), provider=provider, events=(event(),))
    limits = run.engine.run(NOW)
    assert limits.budget_blocked and limits.blocked and not limits.main_completed
    assert len(provider.calls) == 2 and limits.tool_calls == 2
    assert float(run.engine.budget.remaining(NOW)) == pytest.approx(0.1)
    assert len(run.store.data["pending"]) == 1


@pytest.mark.parametrize("ending,reason", [("pause", "pause"), ("stop", "blocked"), ("takeover", "blocked")])
def test_interrupt_between_model_and_tools_preserves_pending(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                                            caplog: pytest.LogCaptureFixture,
                                                            ending: str, reason: str) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(events=(event("dm", kind="dm"),), script=[reply("x_dm_reply", text="example")])
    original = run.provider.chat

    def interrupted(messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> ChatResult:
        result = original(messages, tools, max_tokens)
        if ending == "pause":
            run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "model", NOW)
        elif ending == "takeover":
            run.engine.taken_over = True
        else:
            run.engine.should_stop = lambda: True
        return result

    monkeypatch.setattr(run.provider, "chat", interrupted)
    run.engine.run(NOW)
    assert not run.adapter.executed and len(run.provider.calls) == 1
    assert len(run.store.data["pending"]) == 1
    assert f"reason={reason}" in caplog.text
    assert not any(value in caplog.text for value in ("tool_limit", "action_limit", "conversation_limit"))


@pytest.mark.parametrize("with_tools", [False, True])
def test_stop_during_model_call_completes_only_text_reply(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                                        with_tools: bool) -> None:
    result = reply("x_dm_reply", text="example") if with_tools else ChatResult(text="finished")
    run = runtime(events=(event("pending", kind="dm"),), script=[ChatResult(), result])
    completed: list[Scope] = []
    monkeypatch.setattr(run.adapter, "conversation_done", completed.append, raising=False)

    def stopping() -> None:
        if run.provider.calls:
            run.engine.should_stop = lambda: True

    run.provider.before_chat = stopping
    limits = run.engine.run(NOW)
    assert len(run.provider.calls) == limits.sessions == 2
    assert limits.tool_calls == 0 and not run.adapter.executed
    assert [scope.key for scope in completed] == ([] if with_tools else ["dm:x:c1"])
    assert [item["event_id"] for item in run.store.data["pending"]] == (["pending"] if with_tools else [])
    assert ("dm:x:c1" in run.store.data["session_rounds"]) == with_tools


def test_all_private_conversations_processed_in_one_wake(runtime: RuntimeFactory) -> None:
    incoming = tuple(event(f"dm{i}", kind="dm", conversation=f"c{i}", author=str(1000010 + i)) for i in range(7))
    run = runtime(events=incoming)
    limits = run.engine.run(NOW)
    assert limits.sessions == 8 and limits.main_completed
    assert sessions(run.provider) == ["main", *(f"dm:x:c{i}" for i in range(7))]
    assert not run.store.data["pending"]


@pytest.mark.parametrize("reasoning", ["private reasoning\n原样", ""])
@pytest.mark.parametrize("with_tools", [False, True])
def test_deepseek_reasoning_replayed_on_each_assistant(monkeypatch: pytest.MonkeyPatch,
                                                       reasoning: str, with_tools: bool) -> None:
    data = payload("openai_chat")
    raw = data["choices"][0]["message"]
    raw["reasoning_content"] = reasoning
    if not with_tools:
        raw.pop("tool_calls")
    transport = FakeTransport([response(data), response(data)])
    provider = model(monkeypatch, "openai_chat", transport)
    result = provider.chat(MESSAGES, TOOLS, 64)
    assert result.provider_state == {"protocol": "openai_chat", "data": {"reasoning_content": reasoning}}
    assistant = {"role": "assistant", "content": result.text, "tool_calls": [asdict(call) for call in result.tool_calls],
                 "provider_state": result.provider_state}
    following = ([{"role": "tool", "tool_call_id": "c1", "name": "example_tool", "content": "ok"}]
                 if with_tools else [{"role": "user", "content": "continue"}])
    provider.chat([*MESSAGES, assistant, *following], TOOLS, 64)
    assert transport.body()["messages"][2]["reasoning_content"] == reasoning
    assert bool(transport.body()["messages"][2].get("tool_calls")) == with_tools


@pytest.mark.parametrize("state", [None, {"protocol": "gemini", "data": {"reasoning_content": "opaque"}},
                                    {"protocol": "openai_chat", "data": []},
                                    {"protocol": "openai_chat", "data": {"reasoning_content": 123}}])
def test_chat_without_reasoning_preserves_exact_request_bytes(monkeypatch: pytest.MonkeyPatch, state: Json | None) -> None:
    transport = FakeTransport([response(payload("openai_chat")), response(payload("openai_chat"))])
    provider = model(monkeypatch, "openai_chat", transport)
    result = provider.chat(MESSAGES, [], 16)
    assert result.provider_state is None
    assistant = {"role": "assistant", "content": "OK", "tool_calls": [], "provider_state": state}
    provider.chat([*MESSAGES, assistant], [], 16)
    expected = {"model": "some-model", "messages": [*MESSAGES, {"role": "assistant", "content": "OK"}], "max_tokens": 16}
    assert transport.calls[-1][3] == json.dumps(expected, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("reasoning", [None, 1, {}, []])
def test_nonstring_reasoning_is_not_native_state(monkeypatch: pytest.MonkeyPatch, reasoning: object) -> None:
    data = payload("openai_chat")
    data["choices"][0]["message"]["reasoning_content"] = reasoning
    assert model(monkeypatch, "openai_chat", FakeTransport([response(data)])).chat(MESSAGES, [], 16).provider_state is None


@pytest.mark.parametrize("standard,deepseek,expected", [(None, 40, 40), (20, 40, 20), (0, 40, 0), (None, None, 0)])
def test_deepseek_cache_fallback_and_token_cost(monkeypatch: pytest.MonkeyPatch, standard: int | None,
                                               deepseek: int | None, expected: int) -> None:
    data = payload("openai_chat")
    usage = data["usage"]
    usage.pop("prompt_tokens_details")
    if standard is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": standard}
    if deepseek is not None:
        usage["prompt_cache_hit_tokens"] = deepseek
    result = model(monkeypatch, "openai_chat", FakeTransport([response(data)])).chat(MESSAGES, [], 16)
    assert result.usage.cached_tokens == expected and result.usage.input_tokens == 100 - expected
    assert result.usage.reasoning_tokens == 5
    assert result.cost_source == "tokens"
    assert result.cost_usd == pytest.approx(((100 - expected) * 2 + expected + 30 * 4) / 1e6)


def test_model_version_and_updates_preserve_history() -> None:
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == __version__ == "0.12.0"
    updates = (ROOT / "UPDATES.md").read_text(encoding="utf-8")
    assert "## 0.10.0\n" in updates and "Your monthly allowance still applies." in updates
    assert "## 0.9.0\n" in updates and "## 0.8.0\n" in updates
