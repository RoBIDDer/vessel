from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import logging

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeProvider
from vessel.config import InstanceConfig
from vessel.types import BackoffSignal, ChatResult, PollResult, ToolCall


def heartbeat_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.getMessage().startswith("action=heartbeat ")]


def test_heartbeat_logs_unique_events_sessions_tools_actions_and_budget(runtime: RuntimeFactory,
                                                                       caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    dm = event("dm", kind="dm", text="private-body-marker")
    mention = event("mention", text="public-body-marker")
    adapter = FakeAdapter(polls=[PollResult((dm, mention, mention))], write_price=0.25)
    run = runtime(adapter=adapter, script=[
        ChatResult(tool_calls=(ToolCall("done", "do_nothing"),)),
        ChatResult(tool_calls=(ToolCall("reply", "x_dm_reply", {"text": "reply-body-marker"}),)),
        ChatResult(),
    ])
    run.engine.run(NOW)
    assert heartbeat_lines(caplog) == [
        "action=heartbeat new_events=2 sessions=2 tool_calls=2 actions=1 "
        "remaining_usd=5.0 early_stop=false reason=completed"
    ]
    assert all(marker not in caplog.text for marker in
               ("private-body-marker", "public-body-marker", "reply-body-marker"))
    caplog.clear()
    run.engine.run(NOW + timedelta(minutes=10))
    assert len(heartbeat_lines(caplog)) == 1
    assert "new_events=0 sessions=1 tool_calls=0 actions=0" in heartbeat_lines(caplog)[0]


@pytest.mark.parametrize("skip", ["pause", "budget"])
def test_skipped_heartbeats_each_log_zero_counts(runtime: RuntimeFactory, config: InstanceConfig,
                                                caplog: pytest.LogCaptureFixture, skip: str) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(settings=replace(config, usd_per_month=0 if skip == "budget" else 5))
    if skip == "pause":
        run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "x", NOW)
    run.engine.run(NOW)
    run.engine.run(NOW + timedelta(minutes=10))
    lines = heartbeat_lines(caplog)
    assert len(lines) == 2
    assert all("new_events=0 sessions=0 tool_calls=0 actions=0" in line for line in lines)
    assert all(f"early_stop=true reason={skip}" in line for line in lines)
    assert not run.provider.calls and not run.adapter.polled
    if skip == "budget":
        assert caplog.text.count("action=budget_exhausted") == 1


@pytest.mark.parametrize("stage", ["poll", "provider", "action"])
def test_only_model_reservation_shortfall_logs_budget(runtime: RuntimeFactory,
                                                                      caplog: pytest.LogCaptureFixture,
                                                                      stage: str) -> None:
    caplog.set_level(logging.INFO)
    adapter = FakeAdapter(poll_price=10 if stage == "poll" else 0,
                          write_price=10 if stage == "action" else 0)
    provider = FakeProvider([ChatResult(tool_calls=(ToolCall("post", "x_post", {"text": "example"}),))],
                            estimate=10 if stage == "provider" else 0)
    run = runtime(adapter=adapter, provider=provider)
    run.engine.run(NOW)
    assert len(heartbeat_lines(caplog)) == 1
    if stage == "provider":
        assert "remaining_usd=5.0 early_stop=true reason=budget" in heartbeat_lines(caplog)[0]
        assert not adapter.executed
    else:
        assert adapter.polled[0]["max_cost"] == float("inf")
        assert run.engine.budget.remaining(NOW) == 5
        assert "early_stop=false reason=completed" in heartbeat_lines(caplog)[0]
        assert len(adapter.executed) == 1


def test_large_wake_logs_counters_and_completed(runtime: RuntimeFactory,
                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    calls = tuple(ToolCall(str(i), "x_dm_reply", {"text": f"example {i}"}) for i in range(35))
    run = runtime(events=tuple(event(str(i), kind="dm", conversation=str(i), author=str(1000010 + i)) for i in range(5)),
                  script=[ChatResult(), ChatResult(tool_calls=calls), ChatResult()])
    limits = run.engine.run(NOW)
    assert limits.tool_calls == limits.actions == 35 and limits.sessions == 6
    assert len(heartbeat_lines(caplog)) == 1
    assert "tool_calls=35 actions=35" in heartbeat_lines(caplog)[0]
    assert "early_stop=false reason=completed" in heartbeat_lines(caplog)[0]
    assert not run.store.data["pending"]


def test_pause_during_poll_is_reported(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    adapter = FakeAdapter(polls=[OSError("fictional-secret-marker")],
                          signal=BackoffSignal("global_pause", until=NOW + timedelta(hours=1)))
    run = runtime(adapter=adapter)
    run.engine.run(NOW)
    assert len(heartbeat_lines(caplog)) == 1
    assert "early_stop=true reason=pause" in heartbeat_lines(caplog)[0]
    assert "fictional-secret-marker" not in caplog.text
    assert not run.provider.calls


def test_storage_error_still_logs_summary_without_exception_text(runtime: RuntimeFactory,
                                                                monkeypatch: pytest.MonkeyPatch,
                                                                caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()

    def fail() -> None:
        raise OSError("fictional-secret-marker")

    monkeypatch.setattr(run.memory, "retry_dirty", fail)
    with pytest.raises(OSError):
        run.engine.run(NOW)
    assert len(heartbeat_lines(caplog)) == 1
    assert "early_stop=true reason=error" in heartbeat_lines(caplog)[0]
    assert "fictional-secret-marker" not in caplog.text
