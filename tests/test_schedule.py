"""Timed wake plans and the interruptible loop, with no real sleeps."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import logging
from types import SimpleNamespace

import pytest
import yaml

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeProvider
from tests.test_config import sample
from tests.test_sessions import reply, sessions
from vessel.__main__ import run_loop
from vessel.config import ConfigError, InstanceConfig, load_config
from vessel.core.heartbeat import event_data
from vessel.core.schedule import Wake, plan_sleeps, planned_wake, set_plan, wake_text
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.types import BackoffSignal, ChatResult, Json, PollResult, Scope


def plan(run: SimpleNamespace, **overrides: object) -> Json:
    args = {"minutes": 2, **overrides}
    set_plan(run.store, args, NOW, run.config.heartbeat.max_sleep_minutes,
             run.config.zone)
    return deepcopy(run.store.data["schedule"])


def legacy_plan(run: SimpleNamespace, **overrides: object) -> Json:
    saved = plan(run)
    saved.pop("minutes")
    saved.pop("sleep")
    saved.update(check=["x/mentions", "x/dms"], always_wake=False, wait_up_to=5,
                 quiet_checks=3, reason="wait_limit", note="legacy-note-marker")
    saved.update(overrides)
    run.store.data.update(schedule=deepcopy(saved), schedule_pending=False)
    run.store.save()
    return saved


@pytest.mark.parametrize("value", [0, -1, 1441, True, 1.5, "60", None])
def test_max_sleep_rejects_invalid_config(value: object) -> None:
    data = sample()
    data["heartbeat"]["max_sleep_minutes"] = value
    with pytest.raises(ConfigError):
        load_config(text=yaml.safe_dump(data))


def test_max_sleep_default_and_custom() -> None:
    data = sample()
    data["heartbeat"].pop("max_sleep_minutes")
    assert load_config(text=yaml.safe_dump(data)).heartbeat.max_sleep_minutes == 1440
    data["heartbeat"]["max_sleep_minutes"] = 60
    assert load_config(text=yaml.safe_dump(data)).heartbeat.max_sleep_minutes == 60


@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002"),
                                   Scope("dm", "x", "owner", "1000001", True)])
def test_schedule_tool_is_main_only(runtime: RuntimeFactory, scope: Scope) -> None:
    run = runtime()
    tools = {tool.name: tool for tool in run.engine.sessions.tools(scope)[0]}
    assert ("next_wake" in tools) == (scope.kind == "main")
    if scope.kind == "main":
        tool = tools["next_wake"]
        assert not tool.writes and tool.price_usd == 0
        assert tool.description.startswith("Decide how many minutes to sleep or stay awake watching for messages.")
        assert "sleep: true (default)" in tool.description and "sleep: false" in tool.description
        assert "at least one model call" in tool.description and "1440" in tool.description
        assert "Nothing can wake you" in tool.description and "private conversation listings" in tool.description
        assert "default heartbeat interval" in tool.description
        assert tool.parameters == {"type": "object", "properties": {
            "minutes": {"type": "integer", "minimum": 1, "maximum": 1440},
            "sleep": {"type": "boolean", "default": True},
            "note": {"type": "string", "maxLength": 500}},
            "required": ["minutes"], "additionalProperties": False}


@pytest.mark.parametrize("bad", [
    {}, {"note": "missing-minutes"}, {"minutes": 0}, {"minutes": -1}, {"minutes": 1441},
    {"minutes": True}, {"minutes": "2"}, {"minutes": 1.5}, {"minutes": None},
    {"minutes": 2, "check": []}, {"minutes": 2, "check": ["x/dms"]},
    {"minutes": 2, "always_wake": False}, {"minutes": 2, "always_wake": True},
    {"minutes": 2, "wait_up_to": 5}, {"minutes": 2, "wait_up_to": None},
    {"minutes": 2, "note": "a" * 501}, {"minutes": 2, "note": None},
    {"minutes": 2, "sleep": 0}, {"minutes": 2, "sleep": 1},
    {"minutes": 2, "sleep": "true"}, {"minutes": 2, "sleep": None},
    {"minutes": 2, "unexpected": True},
])
def test_bad_schedule_returns_error_without_changing_plan(runtime: RuntimeFactory, bad: Json) -> None:
    run = runtime(script=[reply("next_wake", **bad), ChatResult()])
    original = plan(run)
    result = run.engine.sessions.run(Scope("main"), "", "", [], NOW,
                                     Limits(), [])
    assert result.completed
    assert json.loads(result.messages[-2]["content"])["error"]
    assert run.store.data["schedule"] == original


def test_only_explicit_false_enables_watching() -> None:
    assert all(plan_sleeps(plan) for plan in (None, {}, {"sleep": True}, {"sleep": 0}, {"sleep": None}))
    assert not plan_sleeps({"sleep": False})


@pytest.mark.parametrize("args", [{"minutes": 1}, {"minutes": 60, "note": "a" * 500}])
def test_schedule_accepts_boundaries_and_uses_configured_maximum(runtime: RuntimeFactory, config: InstanceConfig,
                                                               args: Json) -> None:
    selected = replace(config, heartbeat=replace(config.heartbeat, max_sleep_minutes=60))
    run = runtime(settings=selected, script=[reply("next_wake", **args), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert run.store.data["schedule"]["minutes"] == args["minutes"]
    assert run.store.data["schedule"]["note"] == args.get("note", "")
    tool = next(tool for tool in run.engine.sessions.tools(Scope("main"))[0] if tool.name == "next_wake")
    assert tool.parameters["properties"]["minutes"]["maximum"] == 60
    saved = deepcopy(run.store.data["schedule"])
    with pytest.raises(ValueError, match="Invalid minutes"):
        set_plan(run.store, {"minutes": 61}, NOW, 60, selected.zone)
    assert run.store.data["schedule"] == saved


def test_last_plan_wins_and_costs_no_actions(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(script=[reply("next_wake", minutes=2),
                          reply("next_wake", minutes=30, note="own-note-marker"), ChatResult()])
    result = run.engine.run(NOW)
    saved = run.store.data["schedule"]
    assert result.main_completed and result.actions == 0 and result.tool_calls == 2
    assert saved == {"at": (NOW + timedelta(minutes=30)).isoformat(), "minutes": 30, "sleep": True,
                     "note": "own-note-marker", "decided_at": NOW.isoformat(), "reason": "planned"}
    tool_result = json.loads(run.provider.calls[2][0][-1]["content"])["data"]
    assert tool_result == "Scheduled to wake at 2026-12-04 14:30 (Asia/Shanghai)."
    assert "own-note-marker" not in caplog.text
    assert "action=next_wake_set sleep=true" in caplog.text


@pytest.mark.parametrize("owner", [False, True])
def test_dm_cannot_invoke_schedule_even_by_name(runtime: RuntimeFactory, owner: bool) -> None:
    author = "1000001" if owner else "1000002"
    run = runtime(events=(event(kind="dm", author=author),),
                  script=[ChatResult(), reply("next_wake", minutes=1), ChatResult()])
    run.engine.run(NOW)
    assert run.store.data["schedule"] is None
    assert json.loads(run.provider.calls[2][0][-1]["content"])["error"]


def test_planned_wake_polls_all_adapters_and_streams(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    selected = replace(config, adapters={"x": {"kind": "fake"}, "y": {"kind": "fake"}})
    x, y = FakeAdapter(), FakeAdapter("y")
    run = runtime(settings=selected, adapters={"x": x, "y": y})
    saved = plan(run)
    at = NOW + timedelta(minutes=2)
    result = run.engine.run(at, Wake(at, "planned", saved))
    assert result.main_completed and len(x.polled) == len(y.polled) == 1
    assert x.polled[0]["streams"] is None and y.polled[0]["streams"] is None
    assert sessions(run.provider) == ["main"]
    assert run.store.data["schedule"] is None


def test_empty_planned_wake_calls_model_and_clears_plan(runtime: RuntimeFactory,
                                                      caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()
    plan(run)
    now = NOW + timedelta(minutes=2)
    result = run.engine.run(now, planned_wake(run.store.data, now, run.config.heartbeat))
    assert result.main_completed and result.new_events == 0
    assert len(run.provider.calls) == 1 and run.adapter.polled[-1]["streams"] is None
    assert run.store.data["schedule"] is None and not run.store.data["schedule_pending"]
    assert run.store.data["last_alive"] == now.isoformat()
    assert "Reason: planned" in run.provider.calls[0][0][1]["content"]
    assert "action=quiet_check" not in caplog.text


@pytest.mark.parametrize("pending", [False, True])
def test_planned_wake_processes_new_or_pending_messages(runtime: RuntimeFactory, pending: bool) -> None:
    incoming = event(kind="dm")
    run = runtime(events=() if pending else (incoming,))
    if pending:
        run.store.data["pending"] = [event_data(incoming)]
    saved = plan(run, note="look again")
    result = run.engine.run(NOW + timedelta(minutes=2), Wake(NOW, "planned", saved))
    assert result.main_completed and sessions(run.provider) == ["main", "dm:x:c1"]
    text = run.provider.calls[0][0][1]["content"]
    assert "Your note: look again" in text and "Reason: planned" in text


@pytest.mark.parametrize("completed", [False, True])
def test_poll_progress_is_kept_on_full_wake(runtime: RuntimeFactory, completed: bool) -> None:
    progress = {"mentions": {"latest": "2000009", "done": True} if completed else {"next_token": "unfinished"}}
    run = runtime(adapter=FakeAdapter(polls=[PollResult(cursor="merged", progress=progress, reached_cursor=True)]))
    saved = plan(run)
    run.engine.run(NOW + timedelta(minutes=2), Wake(NOW, "planned", saved))
    assert run.store.data["poll_progress"]["x"] == progress
    assert run.store.data["cursors"]["x"] == "merged"


@pytest.mark.parametrize("failure,reason", [("provider", "default"), ("stop", "default"),
                                            ("budget", "default"), ("pause", "pause_ended"), ("not_run", "default")])
def test_incomplete_or_skipped_main_discards_plan(runtime: RuntimeFactory, config: InstanceConfig,
                                                 failure: str, reason: str) -> None:
    selected = replace(config, usd_per_month=0 if failure == "budget" else 5)
    provider = FakeProvider([reply("next_wake", minutes=2), RuntimeError("fictional failure")])
    if failure == "not_run":
        provider = FakeProvider([RuntimeError("fictional failure")])
    run = runtime(settings=selected, provider=provider,
                  events=(event(kind="dm", author="1000001"),) if failure == "not_run" else ())
    run.engine.should_stop = lambda: failure == "stop" and bool(provider.calls)
    saved = plan(run)
    if failure == "pause":
        run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "x", NOW)
    result = run.engine.run(NOW + timedelta(minutes=2), Wake(NOW, "planned", saved))
    assert not result.main_completed and run.store.data["schedule"] is None
    assert planned_wake(run.store.data, NOW + timedelta(minutes=2), run.config.heartbeat).reason == reason


def test_pause_and_future_restart_use_later_time(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run, minutes=30)
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=20)), "x", NOW)
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat, startup=True)
    assert wake.reason == "planned" and wake.at == NOW + timedelta(minutes=30)
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=40)), "x", NOW)
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat, startup=True)
    assert wake.reason == "pause_ended" and wake.at == NOW + timedelta(minutes=40)


def test_overdue_restart_and_default_jitter(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run)
    now = NOW + timedelta(minutes=3)
    wake = planned_wake(run.store.data, now, run.config.heartbeat, startup=True)
    assert wake.reason == "startup" and wake.at == now
    run.store.data["schedule"] = None
    default = planned_wake(run.store.data, now, run.config.heartbeat, jitter_factor=1.1)
    assert default.reason == "default" and default.at == now + timedelta(minutes=11)


@pytest.mark.parametrize("reason", ["startup", "planned", "default", "pause_ended"])
def test_wake_reason_has_fixed_text(runtime: RuntimeFactory, reason: str) -> None:
    run = runtime()
    saved = plan(run, note="exact own note")
    text = wake_text(Wake(NOW, reason, saved), run.config.zone)
    assert f"Reason: {reason}" in text and "Your note: exact own note" in text
    assert "You asked at 2026-12-04 14:00 to wake at 2026-12-04 14:02." in text
    assert all(word not in text.lower() for word in ("quiet", "checked", "wait_limit", "new events", "pending messages"))
    if reason == "planned":
        assert "the time you chose has arrived" in text


def test_loop_honors_rest_sleeps_at_most_sixty_and_stops(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run, minutes=30)
    elapsed = [NOW]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        elapsed[0] += timedelta(seconds=seconds)

    assert run_loop(run.engine, clock=lambda: elapsed[0], sleep=sleep,
                    should_stop=lambda: len(sleeps) == 2) == 0
    assert sleeps == [60, 60] and not run.provider.calls and not run.adapter.polled
    assert run.store.data["stopped_at"] == elapsed[0].isoformat()


def test_loop_resumes_future_plan_without_startup_wake(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run, minutes=2)
    elapsed = [NOW]

    def sleep(seconds: float) -> None:
        assert not run.provider.calls and not run.adapter.polled
        elapsed[0] += timedelta(seconds=seconds)

    assert run_loop(run.engine, once=True, clock=lambda: elapsed[0], sleep=sleep) == 0
    assert len(run.provider.calls) == 1 and elapsed[0] == NOW + timedelta(minutes=2)
    assert "Reason: planned" in run.provider.calls[0][0][1]["content"]
    assert len(run.adapter.polled) == 1 and run.adapter.polled[0]["streams"] is None


def test_main_runs_on_empty_full_wake_and_clears_previous_plan(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run)
    result = run.engine.run(NOW, Wake(NOW, "startup"))
    assert result.main_completed and sessions(run.provider) == ["main"]
    assert run.store.data["schedule"] is None


def test_unfinished_plan_is_not_resumed_after_process_crash(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run)
    loaded = StateStore(run.data_dir)
    assert loaded.data["schedule"] is None and not loaded.data["schedule_pending"]


def test_completed_plan_survives_state_reload(runtime: RuntimeFactory) -> None:
    run = runtime(script=[reply("next_wake", minutes=30), ChatResult()])
    run.engine.run(NOW)
    loaded = StateStore(run.data_dir)
    wake = planned_wake(loaded.data, NOW + timedelta(minutes=1), run.config.heartbeat, startup=True)
    assert wake.reason == "planned" and wake.at == NOW + timedelta(minutes=30)


@pytest.mark.parametrize("with_minutes", [False, True])
def test_legacy_plan_survives_reload_and_wakes_at_original_time(runtime: RuntimeFactory, with_minutes: bool) -> None:
    run = runtime()
    saved = legacy_plan(run, **({"minutes": 2} if with_minutes else {}))
    loaded = StateStore(run.data_dir)
    run.store.data = loaded.data
    wake = planned_wake(loaded.data, NOW, run.config.heartbeat, startup=True)
    assert wake.reason == "planned" and wake.at == NOW + timedelta(minutes=2)
    assert loaded.data["schedule"] == saved
    now = [NOW]

    def sleep(seconds: float) -> None:
        assert not run.provider.calls and not run.adapter.polled
        now[0] += timedelta(seconds=seconds)

    assert run_loop(run.engine, once=True, clock=lambda: now[0], sleep=sleep) == 0
    assert now[0] == wake.at and sessions(run.provider) == ["main"]
    assert len(run.adapter.polled) == 1 and run.adapter.polled[0]["streams"] is None
    text = run.provider.calls[0][0][1]["content"]
    assert "Reason: planned" in text and "Your note: legacy-note-marker" in text
    assert all(word not in text.lower() for word in ("quiet", "checked", "wait_limit", "pending messages also wake you"))
    assert run.store.data["schedule"] is None


def test_new_plan_replaces_all_legacy_fields(runtime: RuntimeFactory) -> None:
    run = runtime()
    legacy_plan(run)
    saved = plan(run, minutes=30)
    assert saved == {"at": (NOW + timedelta(minutes=30)).isoformat(), "minutes": 30, "sleep": True,
                     "note": "", "decided_at": NOW.isoformat(), "reason": "planned"}


@pytest.mark.parametrize("overdue", [False, True])
def test_loop_starts_immediately_without_future_plan(runtime: RuntimeFactory, overdue: bool) -> None:
    run = runtime()
    if overdue:
        plan(run)
    now = NOW + timedelta(minutes=3)
    assert run_loop(run.engine, once=True, clock=lambda: now,
                    sleep=lambda seconds: pytest.fail("Startup must not wait")) == 0
    assert sessions(run.provider) == ["main"] and len(run.adapter.polled) == 1
    assert "Reason: startup" in run.provider.calls[0][0][1]["content"]


def test_loop_uses_default_interval_after_wake_without_plan(runtime: RuntimeFactory) -> None:
    run = runtime()
    now = [NOW]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert len(run.provider.calls) == len(run.adapter.polled) == 1
        sleeps.append(seconds)
        now[0] += timedelta(seconds=seconds)

    assert run_loop(run.engine, clock=lambda: now[0], sleep=sleep,
                    should_stop=lambda: len(run.provider.calls) == 2, jitter=lambda low, high: 1) == 0
    assert now[0] == NOW + timedelta(minutes=run.config.heartbeat.minutes)
    assert sleeps == [60] * run.config.heartbeat.minutes
    assert len(run.adapter.polled) == 2
    assert "Reason: startup" in run.provider.calls[0][0][1]["content"]
    assert "Reason: default" in run.provider.calls[1][0][1]["content"]


def test_loop_waits_until_pause_ends_and_polls_all_streams(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run, minutes=2)
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=3)), "x", NOW)
    now = [NOW]

    def sleep(seconds: float) -> None:
        assert not run.provider.calls and not run.adapter.polled
        now[0] += timedelta(seconds=seconds)

    assert run_loop(run.engine, once=True, clock=lambda: now[0], sleep=sleep) == 0
    assert now[0] == NOW + timedelta(minutes=3)
    assert sessions(run.provider) == ["main"] and run.adapter.polled[0]["streams"] is None
    assert "Reason: pause_ended" in run.provider.calls[0][0][1]["content"]
