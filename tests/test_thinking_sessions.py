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
from vessel.core.budget import Budget, is_allowance_pool, render_budget
from vessel.core.prompt import system_prompt
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.types import ChatResult, Json, ProviderError, Scope, ToolCall, ToolResult, ToolSpec


def thinking_config(config: InstanceConfig) -> InstanceConfig:
    return replace(config, provider=provider_config({**config.provider, "max_tokens": 64,
        "thinking": {"levels": ["low", "medium", "high"], "max_tokens": {"medium": 128, "high": 256}}}))


def think(reason: str = "An interesting example", identity: str = "think", *, level: str = "high") -> ChatResult:
    return ChatResult(tool_calls=(ToolCall(identity, "set_thinking", {"level": level, "reason": reason}),), cost_usd=0.01)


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
    run.store.data.pop("thinking_changes", None)
    legacy = [{"ts": NOW.isoformat(), "scope": scope.key, "reason": "legacy example"}]
    run.store.data["deep_thinking"] = legacy.copy()
    limits = Limits()
    outcome = run.engine.sessions.run(scope, "system", "user", [], NOW, limits, [])
    assert outcome.completed and not limits.blocked
    assert run.provider.thinking_calls == ["low", "high"]
    assert [call[2] for call in run.provider.calls] == [64, 256]
    assert run.provider.calls[1][0][2]["provider_state"] == state
    tools = run.provider.calls[0][1]
    spec = next(tool for tool in tools if tool.name == "set_thinking")
    assert spec.parameters == {"type": "object", "properties": {
        "level": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 200}},
        "required": ["level", "reason"], "additionalProperties": False}
    assert spec.description == (
        "Choose how deeply to think, from your next step until you change it again or the session ends. "
        "Levels from quickest to deepest: low, medium, high. Every session starts at low. "
        "Deeper levels cost more of your allowance; your ledger shows how many calls each level made and their average cost. "
        "When going deeper, call this on its own, before you answer.")
    assert "think_deeper" not in {tool.name for tool in tools}
    result = tool_results(outcome.messages)[0]["result"]
    assert result == {"data": "Your thinking level is now high. "
        "Images you looked at earlier are no longer visible; view them again if you need them.", "error": False, "target_ids": []}
    expected = [{"ts": NOW.isoformat(), "scope": scope.key, "from": "low", "to": "high", "reason": reason}]
    assert run.store.data["thinking_changes"] == expected
    assert f"action=thinking_changed scope={scope.kind} from=low to=high" in caplog.text and reason not in caplog.text
    assert run.engine.sessions.run(scope, "system", "next user", [], NOW + timedelta(minutes=10), Limits(), []).completed
    assert run.provider.thinking_calls == ["low", "high", "low"]
    assert [call[2] for call in run.provider.calls] == [64, 256, 64]
    assert run.store.data["thinking_changes"] == expected
    assert run.store.data["deep_thinking"] == legacy
    if dry_run:
        assert not run.store.path.exists()
    else:
        assert StateStore(run.data_dir).data["thinking_changes"] == expected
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
    calls.insert(switch_position, ToolCall("think", "set_thinking", {"level": "high", "reason": "Review this first"}))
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
    assert reserved == ["model_low", "model_high"]
    assert not run.adapter.executed and not run.store.data["attempts"] and not run.store.data["completed_actions"]
    assert not run.engine.budget.current(NOW)["reservations"]
    assert limits.actions == limits.sent == 0
    assert run.memory.read("public/before.md") is None and run.memory.read("public/after.md") is None
    results = tool_results(run.provider.calls[1][0])
    assert [result["tool_call_id"] for result in results] == [call.id for call in calls]
    assert [result["name"] for result in results] == [call.name for call in calls]
    assert len(results) == len(calls)
    for item, call in zip(results, calls):
        if call.name == "set_thinking":
            assert not item["result"]["error"]
        else:
            assert item["result"] == {"data": "Not executed: you chose to think more deeply first. Call it again if you still want it.",
                                       "error": True, "target_ids": []}


@pytest.mark.parametrize("arguments", [{}, {"reason": "valid"}, {"level": "high"},
    *[{"level": level, "reason": "valid"} for level in ("other", "High", " high", None, 1, [])],
    {"level": "high", "reason": ""}, {"level": "high", "reason": " \t\n "}, {"level": "high", "reason": "x" * 201},
    {"level": "high", "reason": 1}, {"level": "high", "reason": None}, {"level": "high", "reason": "valid", "extra": True}, "[bad"])
def test_invalid_reason_does_not_switch_or_suppress_tools(runtime: RuntimeFactory, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture, arguments: Json | str) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(settings=thinking_config(config), script=[ChatResult(tool_calls=(
        ToolCall("invalid", "set_thinking", arguments), ToolCall("post", "x_post", {"text": "example"}),
        ToolCall("write", "memory_write", {"path": "public/note.md", "text": "saved"}))), ChatResult()])
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "low"]
    assert [call.name for call, _ in run.adapter.executed] == ["x_post"] and limits.actions == 1
    assert run.memory.read("public/note.md") == "saved"
    result = tool_results(outcome.messages)[0]["result"]
    assert result["error"] and result["data"] in {"Invalid arguments or access denied", "Tool arguments must be a JSON object"}
    assert not run.store.data.get("thinking_changes") and "action=thinking_changed scope=" not in caplog.text


def test_first_valid_deeper_switch_wins_and_suppresses_all_others(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[ChatResult(tool_calls=(
        ToolCall("invalid", "set_thinking", {"level": "high", "reason": " "}),
        ToolCall("same", "set_thinking", {"level": "low", "reason": "stay here"}),
        ToolCall("first", "set_thinking", {"level": "medium", "reason": "first choice"}),
        ToolCall("second", "set_thinking", {"level": "high", "reason": "second choice"}),
        ToolCall("end", "do_nothing"))), ChatResult()])
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "medium"]
    results = tool_results(outcome.messages)
    assert [item["tool_call_id"] for item in results] == ["invalid", "same", "first", "second", "end"]
    assert [item["result"]["error"] for item in results] == [True, True, False, True, True]
    assert all(item["result"]["data"] ==
        "Not executed: you chose to think more deeply first. Call it again if you still want it."
        for index, item in enumerate(results) if index != 2)
    assert [item["reason"] for item in run.store.data["thinking_changes"]] == ["first choice"]


def test_already_deep_does_not_suppress_other_tools(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[think(), ChatResult(tool_calls=(
        ToolCall("post", "x_post", {"text": "example"}), ToolCall("again", "set_thinking", {"level": "high", "reason": "again"}),
        ToolCall("write", "memory_write", {"path": "public/note.md", "text": "saved"}), ToolCall("end", "do_nothing")))])
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high"]
    assert len(run.adapter.executed) == 1 and limits.actions == 1
    assert run.memory.read("public/note.md") == "saved"
    assert all(not item["result"]["error"] for item in tool_results(outcome.messages))
    assert tool_results(outcome.messages)[2]["result"]["data"] == "Your thinking level is already high."
    assert len(run.store.data["thinking_changes"]) == 1


@pytest.mark.parametrize("reason", ["x", "x" * 200])
def test_valid_reason_boundaries_and_history_retention(runtime: RuntimeFactory, config: InstanceConfig, reason: str) -> None:
    run = runtime(settings=thinking_config(config), script=[think(" \n" + reason + "\t "), ChatResult()])
    run.store.data["thinking_changes"] = [{"ts": NOW.isoformat(), "scope": "main", "from": "low", "to": "high",
                                          "reason": str(index)} for index in range(202)]
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    history = StateStore(run.data_dir).data["thinking_changes"]
    assert len(history) == 200 and history[0]["reason"] == "3" and history[-1]["reason"] == reason


@pytest.mark.parametrize("allowance,completed", [(0.2, True), (0.07, False)])
def test_insufficient_deep_reservation_retries_normal_pool(runtime: RuntimeFactory, config: InstanceConfig,
                                                         monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
                                                         allowance: float, completed: bool) -> None:
    caplog.set_level(logging.INFO)
    selected = replace(thinking_config(config), usd_per_month=allowance)
    provider = TokenCostProvider([think(), ChatResult(tool_calls=(
        ToolCall("retry", "set_thinking", {"level": "high", "reason": "try again"}),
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
    assert reservations[:3] == [("model_low", 0.064, True), ("model_high", 0.256, False), ("model_low", 0.064, completed)]
    assert "action=thinking_fallback level=high reason=budget" in caplog.text
    assert not run.engine.budget.current(NOW)["reservations"]
    assert "model_high" not in run.engine.budget.current(NOW)["spent"]
    if completed:
        assert provider.thinking_calls == ["low", "low", "low"]
        assert [call[2] for call in provider.calls] == [64, 64, 64]
        assert len(run.adapter.executed) == 1
        retry = tool_results(outcome.messages)[1]["result"]
        assert retry["error"] and retry["data"] == "Thinking level high is not available for the rest of this session. Available: low, medium."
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
        ChatResult(tool_calls=(ToolCall("retry", "set_thinking", {"level": "high", "reason": "private-retry-reason"}),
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
    assert Decimal(budget["spent"]["model_high"]) == deep_cost
    assert budget["counts"] == {"model_low": 3, "model_high": 1} and not budget["reservations"]
    assert run.engine.budget.remaining(NOW) == Decimal("4.94") - deep_cost
    assert len(run.adapter.executed) == 1 and run.memory.read("public/note.md") == "saved"
    retry = tool_results(outcome.messages)[1]["result"]
    assert retry["error"] and retry["data"] == "Thinking level high is not available for the rest of this session. Available: low, medium."
    assert "action=thinking_fallback level=high reason=failed" in caplog.text
    assert "private-error-marker" not in caplog.text and "private-retry-reason" not in caplog.text
    assert len(run.store.data["thinking_changes"]) == 1
    provider.script.extend([think(), ChatResult(cost_usd=0.01)])
    assert run.engine.sessions.run(Scope("main"), "system", "next user", [], NOW + timedelta(minutes=10), Limits(), []).completed
    assert provider.thinking_calls[-2:] == ["low", "high"] and len(run.store.data["thinking_changes"]) == 2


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
    assert run.engine.budget.current(NOW)["spent"]["model_high"] == "0"
    assert not run.engine.budget.current(NOW)["reservations"]
    assert "action=thinking_fallback" not in caplog.text


def test_deep_pool_spends_allowance_and_renders_calls(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[replace(think(), cost_usd=0.1), ChatResult(cost_usd=0.3)])
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    view = run.engine.budget.view(NOW)
    assert view["spent"] == view["today"] == Decimal("0.4") and view["remaining"] == Decimal("4.6")
    assert view["categories"]["model, high thinking"] == {"amount": Decimal("0.3"), "count": 1}
    rendered = render_budget(view)
    assert "model, high thinking $0.3000 (1 calls, avg $0.3000)" in rendered
    assert "model, low thinking $0.1000 (1 calls, avg $0.1000)" in rendered and "model_high" not in rendered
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
    line = ("You start each session with low thinking. Your thinking levels, from quickest to deepest, are low, medium, high. "
            "Use set_thinking to change level at any time; go deeper before you answer when something is interesting, difficult or important. "
            "Deeper thinking costs more of your allowance; the ledger shows what each level has cost you.\n")
    assert "set_thinking" not in old
    assert configured == old.replace("The budget covers only model calls", line + "The budget covers only model calls")


def test_unconfigured_sessions_keep_old_chat_signature(runtime: RuntimeFactory) -> None:
    class LegacyProvider(FakeProvider):
        def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> ChatResult:
            return super().chat(messages, tools, max_tokens)

    run = runtime(provider=LegacyProvider([ChatResult(tool_calls=(ToolCall("absent", "set_thinking", {"level": "high", "reason": "example"}),)),
                                         ChatResult()]))
    assert run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), []).completed
    assert run.provider.thinking_calls == [None, None]
    assert all("set_thinking" not in {tool.name for tool in tools} for _, tools, _ in run.provider.calls)
    assert tool_results(run.provider.calls[1][0])[0]["result"]["data"] == "Unknown tool"
    assert "thinking_changes" not in run.store.data
    assert run.engine.budget.current(NOW)["counts"] == {"model": 2}


def test_up_down_same_and_every_pool_limit(runtime: RuntimeFactory, config: InstanceConfig,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    provider = TokenCostProvider([think(level="medium"), think(), think(level="medium"),
                                  think(level="low"), think(level="low"), ChatResult(cost_usd=0.02)])
    run = runtime(settings=thinking_config(config), provider=provider)
    reservations: list[tuple[str, float]] = []
    reserve = run.engine.budget.reserve

    def recorded_reserve(pool: str, estimate: float, now: datetime) -> str | None:
        reservations.append((pool, estimate))
        return reserve(pool, estimate, now)

    monkeypatch.setattr(run.engine.budget, "reserve", recorded_reserve)
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed
    assert provider.thinking_calls == ["low", "medium", "high", "medium", "low", "low"]
    assert [call[2] for call in provider.calls] == [64, 128, 256, 128, 64, 64]
    assert reservations == [("model_low", 0.064), ("model_medium", 0.128), ("model_high", 0.256),
                            ("model_medium", 0.128), ("model_low", 0.064), ("model_low", 0.064)]
    assert [(item["from"], item["to"]) for item in run.store.data["thinking_changes"]] == [
        ("low", "medium"), ("medium", "high"), ("high", "medium"), ("medium", "low")]
    assert tool_results(outcome.messages)[-1]["result"]["data"] == "Your thinking level is already low."
    assert run.engine.budget.current(NOW)["counts"] == {"model_low": 3, "model_medium": 2, "model_high": 1}


@pytest.mark.parametrize("target", ["low", "medium"])
def test_downward_batch_executes_in_order_and_do_nothing_ends(runtime: RuntimeFactory, config: InstanceConfig,
                                                            target: str) -> None:
    calls = (ToolCall("post-before", "x_post", {"text": "before"}),
             ToolCall("down", "set_thinking", {"level": "medium", "reason": "first down"}),
             ToolCall("down-again", "set_thinking", {"level": target, "reason": "second choice"}),
             ToolCall("write", "memory_write", {"path": "public/down.md", "text": "after"}),
             ToolCall("post-after", "x_post", {"text": "after"}), ToolCall("end", "do_nothing"),
             ToolCall("late", "memory_write", {"path": "public/late.md", "text": "too late"}))
    run = runtime(settings=thinking_config(config), script=[think(), ChatResult(tool_calls=calls)])
    limits = Limits()
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high"]
    results = tool_results(outcome.messages)[1:]
    assert [item["tool_call_id"] for item in results] == [call.id for call in calls[:-1]]
    assert all(not item["result"]["error"] for item in results)
    assert [call.id for call, _ in run.adapter.executed] == ["post-before", "post-after"]
    assert limits.actions == 2 and run.memory.read("public/down.md") == "after"
    assert run.memory.read("public/late.md") is None
    assert [(item["from"], item["to"]) for item in run.store.data["thinking_changes"]] == [
        ("low", "high"), ("high", "medium"), *([("medium", "low")] if target == "low" else [])]


def test_deeper_choice_is_compared_with_batch_start_level(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    calls = (ToolCall("down", "set_thinking", {"level": "low", "reason": "go down"}),
             ToolCall("end", "do_nothing"),
             ToolCall("up", "set_thinking", {"level": "high", "reason": "go deeper"}),
             ToolCall("again", "set_thinking", {"level": "high", "reason": "duplicate"}))
    run = runtime(settings=thinking_config(config), script=[think(level="medium"),
                  ChatResult(tool_calls=calls), ChatResult()])
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "medium", "high"]
    results = tool_results(outcome.messages)[1:]
    assert [item["tool_call_id"] for item in results] == [call.id for call in calls]
    assert [item["result"]["error"] for item in results] == [True, True, False, True]
    assert [item["to"] for item in run.store.data["thinking_changes"]] == ["medium", "high"]


@pytest.mark.parametrize("failed", ["medium", "high"])
@pytest.mark.parametrize("cause", ["budget", "rejected", "unknown", "exception"])
def test_fallback_truncates_only_failed_and_deeper_levels(runtime: RuntimeFactory, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture,
                                                         failed: str, cause: str) -> None:
    caplog.set_level(logging.INFO)
    selected = thinking_config(config)
    selected = replace(selected, provider=provider_config({**selected.provider, "thinking": {
        "levels": ["low", "medium", "high", "xhigh"],
        "max_tokens": {"medium": 128, "high": 256, "xhigh": 512}}}),
        usd_per_month=(0.1 if failed == "medium" else 0.22) if cause == "budget" else 5)
    available = ["low"] if failed == "medium" else ["low", "medium"]
    calls = (ToolCall("failed", "set_thinking", {"level": failed, "reason": "retry failed"}),
             ToolCall("deeper", "set_thinking", {"level": "xhigh", "reason": "retry deeper"}),
             ToolCall("same", "set_thinking", {"level": "low", "reason": "stay"}),
             ToolCall("write", "memory_write", {"path": "public/fallback.md", "text": "saved"}))
    script: list[ChatResult | Exception] = [think(level=failed)]
    if cause != "budget":
        script.append(RuntimeError("private-failure") if cause == "exception" else ProviderError(cause))
    script.extend([ChatResult(tool_calls=calls, cost_usd=0.01), think(level=available[-1]), ChatResult(cost_usd=0.01)])
    run = runtime(settings=selected, provider=TokenCostProvider(script))
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed
    expected_levels = ["low", *([] if cause == "budget" else [failed]), "low", "low", available[-1]]
    assert run.provider.thinking_calls == expected_levels
    results = tool_results(outcome.messages)[1:5]
    assert [item["result"]["error"] for item in results] == [True, True, False, False]
    for item, level in zip(results[:2], (failed, "xhigh")):
        assert item["result"]["data"] == (f"Thinking level {level} is not available for the rest of this session. "
                                          f"Available: {', '.join(available)}.")
    assert run.memory.read("public/fallback.md") == "saved"
    assert f"action=thinking_fallback level={failed} reason={'budget' if cause == 'budget' else 'failed'}" in caplog.text
    assert "private-failure" not in caplog.text
    spent = run.engine.budget.current(NOW)["spent"]
    if cause == "budget":
        assert "model_" + failed not in spent
    else:
        assert Decimal(spent["model_" + failed]) == (Decimal(0) if cause == "rejected" else
                                                    Decimal("0.128" if failed == "medium" else "0.256"))


def test_repeated_fallback_never_reenables_unavailable_levels(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=thinking_config(config), script=[think(), ProviderError("rejected"),
        think(level="medium"), ProviderError("rejected"), ChatResult(tool_calls=(
            ToolCall("high", "set_thinking", {"level": "high", "reason": "retry"}),
            ToolCall("medium", "set_thinking", {"level": "medium", "reason": "retry"}),
            ToolCall("end", "do_nothing")))])
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and run.provider.thinking_calls == ["low", "high", "low", "medium", "low"]
    assert all(item["result"]["data"].endswith("Available: low.") for item in tool_results(outcome.messages)[2:4])


@pytest.mark.parametrize("kind", ["rejected", "unknown", "exception", "auth", "rate_limited"])
def test_first_level_failure_keeps_existing_stop_behavior(runtime: RuntimeFactory, config: InstanceConfig, kind: str) -> None:
    failure = RuntimeError("example failure") if kind == "exception" else ProviderError(kind)
    run = runtime(settings=thinking_config(config), provider=TokenCostProvider([failure, ChatResult()]))
    limits = Limits()
    assert not run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, []).completed
    assert limits.blocked and run.provider.thinking_calls == ["low"]
    assert not run.store.data.get("thinking_changes")
    assert run.engine.budget.current(NOW)["counts"] == {"model_low": 1}


@pytest.mark.parametrize("pool,expected", [("model", True), ("model_deep", True), ("provider", True), ("draw", True),
    ("model_low", True), ("model_medium", True), ("model_xhigh", True), ("model_custom", True),
    ("model_", False), ("model_High", False), ("model_low2", False), ("model_low_more", False), ("x_post", False)])
def test_allowance_pool_pattern(pool: str, expected: bool) -> None:
    assert is_allowance_pool(pool) is expected


def test_all_level_pools_survive_current_and_historical_migration(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime()
    budget = run.engine.budget
    for pool, amount in (("model", 0.1), ("model_deep", 0.2), ("model_low", 0.3), ("model_custom", 0.4)):
        token = budget.reserve(pool, amount, NOW)
        assert token is not None
        budget.settle(token, amount, NOW)
    held = budget.reserve("model_medium", 0.5, NOW)
    assert held is not None
    previous = budget.current(NOW)
    # Include an old platform entry to force the migration while preserving model pools.
    previous["spent"]["x_post"] = "7"
    previous["counts"]["x_post"] = 1
    budget.current(NOW + timedelta(days=32))
    run.store.save()
    restored = StateStore(run.data_dir)
    reloaded = Budget(restored, 5, config.zone)
    history = restored.data["budget_history"][NOW.strftime("%Y-%m")]
    assert history["spent"] == {"model": "0.1", "model_deep": "0.2", "model_low": "0.3", "model_custom": "0.4"}
    assert history["counts"] == {"model": 1, "model_deep": 1, "model_low": 1, "model_custom": 1}
    assert "platform" not in history["reservations"][held]
    assert restored.data["platform_spend"] == {NOW.strftime("%Y-%m"): {"spent": {"x_post": "7"}, "counts": {"x_post": 1}}}
    view = reloaded.view(NOW)
    assert view["spent"] == Decimal("1.0") and view["remaining"] == Decimal("3.5")
    rendered = render_budget(view)
    assert "deep thinking $0.2000 (1 calls, avg $0.2000)" in rendered
    assert "model $0.1000 (1 calls, avg $0.1000)" in rendered
    assert "model, low thinking $0.3000 (1 calls, avg $0.3000)" in rendered
    assert "model, custom thinking $0.4000 (1 calls, avg $0.4000)" in rendered
    assert "x_post" not in rendered


@pytest.mark.parametrize("cause", ["budget", "rejected"])
def test_custom_order_and_first_level_limit_apply_on_fallback(runtime: RuntimeFactory, config: InstanceConfig,
                                                             monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    selected = replace(config, usd_per_month=0.2 if cause == "budget" else 5,
        provider=provider_config({**config.provider, "max_tokens": 64, "thinking": {
            "levels": ["quick", "careful"], "max_tokens": {"quick": 96, "careful": 256}}}))
    script: list[ChatResult | Exception] = [think(level="careful")]
    if cause != "budget":
        script.append(ProviderError(cause))
    script.append(ChatResult())
    run = runtime(settings=selected, provider=TokenCostProvider(script))
    reservations: list[tuple[str, float]] = []
    reserve = run.engine.budget.reserve

    def recorded_reserve(pool: str, estimate: float, now: datetime) -> str | None:
        reservations.append((pool, estimate))
        return reserve(pool, estimate, now)

    monkeypatch.setattr(run.engine.budget, "reserve", recorded_reserve)
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed
    assert reservations == [("model_quick", 0.096), ("model_careful", 0.256), ("model_quick", 0.096)]
    assert run.provider.thinking_calls == (["quick", "quick"] if cause == "budget" else ["quick", "careful", "quick"])
    spec = next(tool for tool in run.provider.calls[0][1] if tool.name == "set_thinking")
    assert spec.parameters["properties"]["level"]["enum"] == ["quick", "careful"]
    assert "Levels from quickest to deepest: quick, careful. Every session starts at quick." in spec.description
    prompt = system_prompt({}, Scope("main"), selected)
    assert "You start each session with quick thinking." in prompt
    assert "from quickest to deepest, are quick, careful." in prompt
