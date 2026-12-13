"""Session-local thinking, batch suppression, fallback, privacy and allowance accounting."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import logging

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeAdapter, FakeProvider
from vessel.config import InstanceConfig, provider_config
from vessel.core.budget import Budget, render_budget
from vessel.core.prompt import system_prompt
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.types import ChatResult, Json, ProviderError, Scope, ToolCall, ToolResult, ToolSpec


def thinking_config(config: InstanceConfig) -> InstanceConfig:
    return replace(config, provider=provider_config({**config.provider, "max_tokens": 64,
        "thinking": {"normal": "low", "deep": "high", "deep_max_tokens": 256}}))


def think(reason: str = "An interesting example", identity: str = "think") -> ChatResult:
    return ChatResult(tool_calls=(ToolCall(identity, "think_deeper", {"reason": reason}),), cost_usd=0.01)


def tool_results(messages: list[Json]) -> list[Json]:
    return [{**message, "result": json.loads(message["content"])} for message in messages if message["role"] == "tool"]


class TokenCostProvider(FakeProvider):
    def estimate_max_cost(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        return max_tokens / 1000


@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002")])
@pytest.mark.parametrize("dry_run", [False, True])
def test_switch_is_local_records_reason_and_replays_state(runtime: RuntimeFactory, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture, scope: Scope,
                                                         dry_run: bool) -> None:
    caplog.set_level(logging.INFO)
    reason = "private-reason-marker"
    state = {"protocol": "openai_responses", "data": [{"type": "reasoning", "encrypted_content": "opaque-example"}]}
    run = runtime(settings=thinking_config(config), dry_run=dry_run, script=[
        replace(think("  " + reason + " \n"), provider_state=state), ChatResult(cost_usd=0.02), ChatResult(cost_usd=0.03)])
    # Simulate an old state, including when the next run uses the same runner.
    run.store.data.pop("deep_thinking", None)
    limits = Limits()
    outcome = run.engine.sessions.run(scope, "system", "user", [], NOW, limits, [])
    assert outcome.completed and not limits.blocked
    assert run.provider.thinking_calls == ["low", "high"]
    assert [call[2] for call in run.provider.calls] == [64, 256]
    assert run.provider.calls[1][0][2]["provider_state"] == state
    tools = run.provider.calls[0][1]
    spec = next(tool for tool in tools if tool.name == "think_deeper")
    assert spec.parameters == {"type": "object", "properties": {"reason": {"type": "string", "minLength": 1, "maxLength": 200}},
                               "required": ["reason"], "additionalProperties": False}
    assert spec.description == (
        "Think carefully for the rest of this session. You start each session with quick thinking; "
        "use this when something is interesting, difficult or important and you want to think it over before answering. "
        "Call it on its own, before you answer. It costs more of your allowance. The next session starts with quick thinking again.")
    result = tool_results(outcome.messages)[0]["result"]
    assert result == {"data": "You are now thinking deeply until this session ends. "
        "Images you looked at earlier are no longer visible; view them again if you need them.", "error": False, "target_ids": []}
    expected = [{"ts": NOW.isoformat(), "scope": scope.key, "reason": reason}]
    assert run.store.data["deep_thinking"] == expected
    assert f"action=deep_thinking scope={scope.kind}" in caplog.text and reason not in caplog.text
    assert run.engine.sessions.run(scope, "system", "next user", [], NOW + timedelta(minutes=10), Limits(), []).completed
    assert run.provider.thinking_calls == ["low", "high", "low"]
    assert [call[2] for call in run.provider.calls] == [64, 256, 64]
    assert run.store.data["deep_thinking"] == expected
    if dry_run:
        assert not run.store.path.exists()
    else:
        assert StateStore(run.data_dir).data["deep_thinking"] == expected
    assert limits.actions == limits.sent == 0


@pytest.mark.parametrize("switch_position", [0, 3, 6])
def test_switch_suppresses_entire_batch_before_any_side_effect(runtime: RuntimeFactory, config: InstanceConfig,
                                                              monkeypatch: pytest.MonkeyPatch, switch_position: int) -> None:
    calls = [ToolCall("post-before", "x_post", {"text": "example before"}),
             ToolCall("end-before", "do_nothing"),
             ToolCall("write-before", "memory_write", {"path": "public/before.md", "text": "before"}),
             ToolCall("post-after", "x_post", {"text": "example after"}),
             ToolCall("write-after", "memory_write", {"path": "public/after.md", "text": "after"}),
             ToolCall("end-after", "do_nothing")]
    calls.insert(switch_position, ToolCall("think", "think_deeper", {"reason": "Review this first"}))
    run = runtime(settings=thinking_config(config), adapter=FakeAdapter(write_price=0.5),
                  script=[ChatResult(tool_calls=tuple(calls)), ChatResult()])
    reserved: list[str] = []
    reserve = run.engine.budget.reserve

    def recorded_reserve(pool: str, estimate: float, now: datetime) -> str | None:
        reserved.append(pool)
        return reserve(pool, estimate, now)

    monkeypatch.setattr(run.engine.budget, "reserve", recorded_reserve)
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high"]
    assert reserved == ["model", "model_deep"]
    assert not run.adapter.executed and not run.store.data["attempts"] and not run.store.data["completed_actions"]
    assert not run.engine.budget.current(NOW)["reservations"]
    assert limits.actions == limits.sent == 0
    assert run.memory.read("public/before.md") is None and run.memory.read("public/after.md") is None
    results = tool_results(run.provider.calls[1][0])
    assert [result["tool_call_id"] for result in results] == [call.id for call in calls]
    assert [result["name"] for result in results] == [call.name for call in calls]
    assert len(results) == len(calls)
    for item, call in zip(results, calls):
        if call.name == "think_deeper":
            assert not item["result"]["error"]
        else:
            assert item["result"] == {"data": "Not executed: you chose to think deeply first. Call it again if you still want it.",
                                       "error": True, "target_ids": []}


@pytest.mark.parametrize("arguments", [{}, {"reason": ""}, {"reason": " \t\n "}, {"reason": "x" * 201},
    {"reason": 1}, {"reason": None}, {"reason": "valid", "extra": True}, "[bad"])
def test_invalid_reason_does_not_switch_or_suppress_tools(runtime: RuntimeFactory, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture, arguments: Json | str) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(settings=thinking_config(config), script=[ChatResult(tool_calls=(
        ToolCall("invalid", "think_deeper", arguments), ToolCall("post", "x_post", {"text": "example"}),
        ToolCall("write", "memory_write", {"path": "public/note.md", "text": "saved"}))), ChatResult()])
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "low"]
    assert [call.name for call, _ in run.adapter.executed] == ["x_post"] and limits.actions == 1
    assert run.memory.read("public/note.md") == "saved"
    result = tool_results(outcome.messages)[0]["result"]
    assert result["error"] and result["data"] in {"Invalid arguments or access denied", "Tool arguments must be a JSON object"}
    assert not run.store.data.get("deep_thinking") and "action=deep_thinking scope=" not in caplog.text


def test_first_valid_switch_wins_duplicates_are_successful(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[ChatResult(tool_calls=(
        ToolCall("invalid", "think_deeper", {"reason": " "}),
        ToolCall("first", "think_deeper", {"reason": "first choice"}),
        ToolCall("second", "think_deeper", {"reason": "second choice"}),
        ToolCall("end", "do_nothing"))), ChatResult()])
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high"]
    results = tool_results(outcome.messages)
    assert [item["tool_call_id"] for item in results] == ["invalid", "first", "second", "end"]
    assert [item["result"]["error"] for item in results] == [True, False, False, True]
    assert results[2]["result"]["data"] == "You are already thinking deeply."
    assert [item["reason"] for item in run.store.data["deep_thinking"]] == ["first choice"]


def test_already_deep_does_not_suppress_other_tools(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[think(), ChatResult(tool_calls=(
        ToolCall("post", "x_post", {"text": "example"}), ToolCall("again", "think_deeper", {"reason": "again"}),
        ToolCall("write", "memory_write", {"path": "public/note.md", "text": "saved"}), ToolCall("end", "do_nothing")))])
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high"]
    assert len(run.adapter.executed) == 1 and limits.actions == 1
    assert run.memory.read("public/note.md") == "saved"
    assert all(not item["result"]["error"] for item in tool_results(outcome.messages))
    assert tool_results(outcome.messages)[2]["result"]["data"] == "You are already thinking deeply."
    assert len(run.store.data["deep_thinking"]) == 1


@pytest.mark.parametrize("reason", ["x", "x" * 200])
def test_valid_reason_boundaries_and_history_retention(runtime: RuntimeFactory, config: InstanceConfig, reason: str) -> None:
    run = runtime(settings=thinking_config(config), script=[think(" \n" + reason + "\t "), ChatResult()])
    run.store.data["deep_thinking"] = [{"ts": NOW.isoformat(), "scope": "main", "reason": str(index)} for index in range(202)]
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    history = StateStore(run.data_dir).data["deep_thinking"]
    assert len(history) == 200 and history[0]["reason"] == "3" and history[-1]["reason"] == reason


@pytest.mark.parametrize("allowance,completed", [(0.2, True), (0.07, False)])
def test_insufficient_deep_reservation_retries_normal_pool(runtime: RuntimeFactory, config: InstanceConfig,
                                                         monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
                                                         allowance: float, completed: bool) -> None:
    caplog.set_level(logging.INFO)
    selected = replace(thinking_config(config), usd_per_month=allowance)
    provider = TokenCostProvider([think(), ChatResult(tool_calls=(
        ToolCall("retry", "think_deeper", {"reason": "try again"}),
        ToolCall("post", "x_post", {"text": "example"})), cost_usd=0.01), ChatResult(cost_usd=0.01)])
    run = runtime(settings=selected, provider=provider)
    reservations: list[tuple[str, float, bool]] = []
    reserve = run.engine.budget.reserve

    def recorded_reserve(pool: str, estimate: float, now: datetime) -> str | None:
        token = reserve(pool, estimate, now)
        reservations.append((pool, estimate, token is not None))
        return token

    monkeypatch.setattr(run.engine.budget, "reserve", recorded_reserve)
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed == completed
    assert reservations[:3] == [("model", 0.064, True), ("model_deep", 0.256, False), ("model", 0.064, completed)]
    assert "action=deep_thinking_stopped reason=budget" in caplog.text
    assert not run.engine.budget.current(NOW)["reservations"]
    assert "model_deep" not in run.engine.budget.current(NOW)["spent"]
    if completed:
        assert provider.thinking_calls == ["low", "low", "low"]
        assert [call[2] for call in provider.calls] == [64, 64, 64]
        assert len(run.adapter.executed) == 1
        retry = tool_results(outcome.messages)[1]["result"]
        assert retry["error"] and retry["data"] == "Deep thinking is not available right now; continue with quick thinking."
    else:
        assert provider.thinking_calls == ["low"] and not run.adapter.executed
        assert limits.blocked and limits.budget_blocked


@pytest.mark.parametrize("kind,deep_cost", [("rejected", Decimal(0)), ("unknown", Decimal("0.256")),
                                         ("exception", Decimal("0.256"))])
def test_deep_failure_settles_then_finishes_in_normal_mode(runtime: RuntimeFactory, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture, kind: str, deep_cost: Decimal) -> None:
    caplog.set_level(logging.INFO)
    state = {"protocol": "example", "data": [{"signature": "opaque-example"}]}
    error = RuntimeError("private-error-marker") if kind == "exception" else ProviderError(kind)
    provider = TokenCostProvider([replace(think(), provider_state=state), error,
        ChatResult(tool_calls=(ToolCall("retry", "think_deeper", {"reason": "private-retry-reason"}),
            ToolCall("post", "x_post", {"text": "example"}),
            ToolCall("write", "memory_write", {"path": "public/note.md", "text": "saved"})), cost_usd=0.02),
        ChatResult(cost_usd=0.03)])
    run = runtime(settings=thinking_config(config), provider=provider)
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and not limits.blocked and not run.engine.backoff.paused(NOW)
    assert provider.thinking_calls == ["low", "high", "low", "low"]
    assert [call[2] for call in provider.calls] == [64, 256, 64, 64]
    assert provider.calls[2][0] == provider.calls[1][0]
    assert provider.calls[2][0][2]["provider_state"] == state
    budget = run.engine.budget.current(NOW)
    assert Decimal(budget["spent"]["model_deep"]) == deep_cost
    assert budget["counts"] == {"model": 3, "model_deep": 1} and not budget["reservations"]
    assert run.engine.budget.remaining(NOW) == Decimal("4.94") - deep_cost
    assert len(run.adapter.executed) == 1 and run.memory.read("public/note.md") == "saved"
    retry = tool_results(outcome.messages)[1]["result"]
    assert retry["error"] and retry["data"] == "Deep thinking is not available right now; continue with quick thinking."
    assert "action=deep_thinking_stopped reason=failed" in caplog.text
    assert "private-error-marker" not in caplog.text and "private-retry-reason" not in caplog.text
    assert len(run.store.data["deep_thinking"]) == 1
    provider.script.extend([think(), ChatResult(cost_usd=0.01)])
    assert run.engine.sessions.run(Scope("main"), "system", "next user", [], NOW + timedelta(minutes=10), Limits(), []).completed
    assert provider.thinking_calls[-2:] == ["low", "high"] and len(run.store.data["deep_thinking"]) == 2


@pytest.mark.parametrize("kind,minutes", [("rate_limited", 20), ("auth", 60)])
def test_deep_auth_and_rate_limits_still_pause(runtime: RuntimeFactory, config: InstanceConfig,
                                             caplog: pytest.LogCaptureFixture, kind: str, minutes: int) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(settings=thinking_config(config), provider=TokenCostProvider([
        think(), ProviderError(kind, NOW + timedelta(minutes=20)), ChatResult()]))
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert not outcome.completed and limits.blocked
    assert run.provider.thinking_calls == ["low", "high"]
    assert run.engine.backoff.paused(NOW)
    assert run.store.data["backoff"]["until"] == (NOW + timedelta(minutes=minutes)).isoformat()
    assert run.engine.budget.current(NOW)["spent"]["model_deep"] == "0"
    assert not run.engine.budget.current(NOW)["reservations"]
    assert "action=deep_thinking_stopped" not in caplog.text


def test_deep_pool_spends_allowance_and_renders_calls(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[replace(think(), cost_usd=0.1), ChatResult(cost_usd=0.3)])
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    view = run.engine.budget.view(NOW)
    assert view["spent"] == view["today"] == Decimal("0.4") and view["remaining"] == Decimal("4.6")
    assert view["categories"]["deep thinking"] == {"amount": Decimal("0.3"), "count": 1}
    rendered = render_budget(view)
    assert "deep thinking $0.3000 (1 calls, avg $0.3000)" in rendered
    assert "model $0.1000 (1 calls, avg $0.1000)" in rendered and "model_deep" not in rendered
    # Reloading budget state must not migrate deep calls into platform spending.
    restored = StateStore(run.data_dir)
    budget = Budget(restored, 5, config.zone)
    assert budget.remaining(NOW) == Decimal("4.6") and not restored.data.get("platform_spend")
    assert budget.view(NOW)["categories"] == view["categories"]


def test_switch_retains_existing_image_retirement(runtime: RuntimeFactory, config: InstanceConfig,
                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime(settings=thinking_config(config), script=[
        ChatResult(tool_calls=(ToolCall("view", "image_view", {"ref": "x1"}),)), think(), ChatResult()])

    def show_image(call: ToolCall, scope: Scope, reminders: list[dict[str, str]], now: datetime) -> ToolResult:
        assert call.name == "image_view"
        run.engine.sessions.shown_drawings = [{"type": "text", "text": "[Image x1]"},
            {"type": "image", "mime": "image/png", "data": "fictional-image-data"}]
        return ToolResult({"viewed": True})

    monkeypatch.setattr(run.engine.sessions, "_core", show_image)
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    assert run.provider.thinking_calls == ["low", "low", "high"]
    assert any(part["type"] == "image" for part in run.provider.calls[1][0][-1]["content"])
    deep_messages = run.provider.calls[2][0]
    assert not any(part["type"] == "image" for message in deep_messages if isinstance(message["content"], list)
                   for part in message["content"])
    assert "[image shown]" in json.dumps(deep_messages)


@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002")])
def test_prompt_only_adds_thinking_line_when_configured(config: InstanceConfig, scope: Scope) -> None:
    old = system_prompt({"soul": "Example soul"}, scope, config)
    configured = system_prompt({"soul": "Example soul"}, scope, thinking_config(config))
    line = ("You start each session with quick thinking. When something is interesting, difficult or important "
            "and you want to think it over, call think_deeper before you answer; it lasts until the session ends "
            "and costs more of your allowance.\n")
    assert "think_deeper" not in old
    assert configured == old.replace("The budget covers only model calls", line + "The budget covers only model calls")


def test_unconfigured_sessions_keep_old_chat_signature(runtime: RuntimeFactory) -> None:
    class LegacyProvider(FakeProvider):
        def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> ChatResult:
            return super().chat(messages, tools, max_tokens)

    run = runtime(provider=LegacyProvider([ChatResult(tool_calls=(ToolCall("absent", "think_deeper", {"reason": "example"}),)),
                                         ChatResult()]))
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    assert run.provider.thinking_calls == [None, None]
    assert all("think_deeper" not in {tool.name for tool in tools} for _, tools, _ in run.provider.calls)
    assert tool_results(run.provider.calls[1][0])[0]["result"]["data"] == "Unknown tool"
    assert "deep_thinking" not in run.store.data
