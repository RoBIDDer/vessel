from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeMemory, FakeProvider
from tests.fakes.guards import ExampleGuard
from vessel.config import InstanceConfig
from vessel.types import BackoffSignal, ChatResult, MemoryHit, PollResult, ProviderError, ToolCall, ToolResult


def reply(name: str, /, **arguments: object) -> ChatResult:
    return ChatResult(tool_calls=(ToolCall("call1", name, arguments),))


def prompts(provider: FakeProvider) -> list[str]:
    return [messages[1]["content"] for messages, _, _ in provider.calls]


def sessions(provider: FakeProvider) -> list[str]:
    return [next(line.removeprefix("Session: ") for line in prompt.splitlines() if line.startswith("Session: "))
            for prompt in prompts(provider)]


def test_fixed_dm_recipient_and_main_has_no_private_body(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    private = "private-body-marker"
    run = runtime(events=(event(kind="dm", text=private),), script=[
        ChatResult(),
        reply("x_dm_reply", text="example answer", recipient_id="1000003", conversation_id="wrong", to="wrong"),
        ChatResult(), ChatResult(),
    ])
    run.engine.run(NOW)
    call, scope = run.adapter.executed[0]
    assert call.arguments == {"text": "example answer", "recipient_id": "1000002", "conversation_id": "c1"}
    assert scope.conversation_id == "c1"
    dm_tools = run.provider.calls[1][1]
    assert "x_post" not in [tool.name for tool in dm_tools]
    spec = next(tool for tool in dm_tools if tool.name == "x_dm_reply")
    assert "recipient_id" not in spec.parameters["properties"]
    main_messages = [messages for messages, _, _ in run.provider.calls
                     if "Session: main\n" in messages[1]["content"]]
    assert main_messages
    assert private not in json.dumps(main_messages)
    assert "processed, sent 1 messages" in json.dumps(run.store.data["conversation_reports"])
    run.engine.run(NOW + timedelta(minutes=10))
    assert "processed, sent 1 messages" in run.provider.calls[-1][0][1]["content"]
    assert private not in caplog.text
    assert "action=recipient_override_ignored" in caplog.text


def test_public_tool_is_unavailable_inside_dm(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(kind="dm"),), script=[ChatResult(), reply("x_post", text="should not publish"), ChatResult()])
    run.engine.run(NOW)
    assert not run.adapter.executed
    assert "Unknown tool" in json.dumps(run.provider.calls[2][0])


@pytest.mark.parametrize("action", ["reply", "repost", "quote"])
def test_fabricated_target_is_rejected_without_charge(runtime: RuntimeFactory, action: str) -> None:
    adapter = FakeAdapter(write_price=0.5)
    run = runtime(adapter=adapter, script=[reply(f"x_{action}", target_id="invented", text="example"), ChatResult()])
    run.engine.run(NOW)
    assert not adapter.executed
    assert run.engine.budget.remaining(NOW) == 5
    assert "Target is not present" in json.dumps(run.provider.calls[1][0])


def test_targets_from_timeline_can_be_used_only_after_read(runtime: RuntimeFactory) -> None:
    adapter = FakeAdapter(results=[ToolResult({"posts": [{"id": "post1"}]}, target_ids=("post1",)), ToolResult({"ok": True})])
    run = runtime(adapter=adapter, script=[reply("x_timeline"), reply("x_repost", target_id="post1"), ChatResult()])
    run.engine.run(NOW)
    assert [call.name for call, _ in adapter.executed] == ["x_timeline", "x_repost"]
    assert "post1" in json.dumps(run.provider.calls[1][0])


def test_target_ids_are_platform_qualified(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    selected = replace(config, adapters={"x": {"kind": "fake"}, "y": {"kind": "fake"}})
    x = FakeAdapter(polls=[PollResult((event(event_id="post1"),))])
    y = FakeAdapter("y")
    run = runtime(settings=selected, adapters={"x": x, "y": y}, script=[reply("y_like", target_id="post1"), ChatResult()])
    run.engine.run(NOW)
    assert not y.executed


def test_main_then_private_conversations_in_arrival_order(runtime: RuntimeFactory) -> None:
    events = (
        event("other-late", kind="dm", author="1000003", conversation="late", at=NOW - timedelta(minutes=1)),
        event("other-early", kind="dm", author="1000002", conversation="early", at=NOW - timedelta(minutes=3)),
        event("owner", kind="dm", author="1000001", conversation="owner", at=NOW),
        event("owner-mention", author="1000001"),
    )
    run = runtime(events=events)
    run.engine.run(NOW)
    assert sessions(run.provider) == ["main", "dm:x:late", "dm:x:early", "dm:x:owner"]


def test_owner_tools_do_not_defer_other_conversations(runtime: RuntimeFactory) -> None:
    run = runtime(events=(
        event("other", kind="dm", conversation="other"),
        event("owner", kind="dm", author="1000001", conversation="owner"),
    ), script=[*[reply("memory_list", prefix="public/") for _ in range(31)], reply("do_nothing")])
    first = run.engine.run(NOW)
    assert first.tool_calls == 32
    assert sessions(run.provider)[-2:] == ["dm:x:other", "dm:x:owner"]
    assert not run.store.data["pending"]
    run.engine.run(NOW + timedelta(minutes=10))
    assert not run.store.data["pending"]
    assert "dm:x:other" in sessions(run.provider)


def test_completed_action_not_resent_and_other_dm_runs_same_wake(runtime: RuntimeFactory) -> None:
    call = reply("x_dm_reply", text="one response")
    run = runtime(events=(
        event("owner", kind="dm", author="1000001", conversation="owner"),
        event("other", kind="dm", conversation="other"),
    ), script=[ChatResult(), call, call, ChatResult(), ChatResult()])
    first = run.engine.run(NOW)
    assert first.actions == 1
    assert len(run.adapter.executed) == 1
    assert not run.store.data["pending"]
    assert "processed, sent 1 messages" in json.dumps(run.store.data["conversation_reports"])
    run.engine.run(NOW + timedelta(minutes=10))
    assert len(run.adapter.executed) == 1
    assert not run.store.data["pending"]


def test_newly_polled_events_do_not_reset_incomplete_action_deduplication(runtime: RuntimeFactory) -> None:
    adapter = FakeAdapter(polls=[PollResult((event("e1"),)), PollResult((event("e2"),))])
    call = reply("x_reply", target_id="e1", text="example")
    run = runtime(adapter=adapter, script=[call, ProviderError("rejected"), call, ChatResult()])
    run.engine.run(NOW)
    assert len(adapter.executed) == 1
    run.engine.run(NOW + timedelta(minutes=10))
    assert len(adapter.executed) == 1
    assert not run.store.data["pending"]


def test_all_dm_sessions_include_owner_and_main_still_runs(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event("other", kind="dm", conversation="other"),
                          event("owner", kind="dm", author="1000001", conversation="owner"),
                          *(event(f"dm{i}", kind="dm", author=str(1000010 + i), conversation=f"c{i}") for i in range(4))))
    run.engine.run(NOW)
    assert sessions(run.provider) == ["main", "dm:x:other", "dm:x:owner", *(f"dm:x:c{i}" for i in range(4))]
    assert not run.store.data["pending"]


def test_group_events_are_archived_but_never_given_to_model(runtime: RuntimeFactory) -> None:
    body = "group-body-marker"
    run = runtime(events=(event(kind="dm", text=body, group=True),))
    run.engine.run(NOW)
    assert body not in json.dumps(run.provider.calls, default=str)
    assert not run.store.data["pending"]
    assert body in next(run.ledger.root.rglob("*.jsonl")).read_text(encoding="utf-8")


def test_prompt_contains_local_time_budget_and_summary_files(runtime: RuntimeFactory) -> None:
    backend = FakeMemory({
        "public/monthly/2026-11.md": "monthly example",
        "public/yearly/2025.md": "yearly example",
        "public/daily/2026-12-03.md": "daily example",
        "public/weekly/2026-w49.md": "weekly example",
        "private/yearly/2025.md": "private-summary-marker",
    })
    run = runtime(backend=backend)
    run.engine.run(NOW)
    prompt = prompts(run.provider)[0]
    assert "2026-12-04T14:00:00+08:00" in prompt
    assert "Friday" in prompt
    assert "Total $5.00" in prompt and "remaining $5.00" in prompt
    assert all(text in prompt for text in ("monthly example", "yearly example", "daily example", "weekly example"))
    assert "private-summary-marker" not in json.dumps(run.provider.calls, default=str)


def test_dm_reads_only_own_summaries_and_owner_private(runtime: RuntimeFactory) -> None:
    backend = FakeMemory({"users/x-1000002/yearly/2025.md": "own marker",
                          "users/x-1000003/yearly/2025.md": "other marker",
                          "private/yearly/2025.md": "owner marker"})
    run = runtime(backend=backend, events=(event("other", kind="dm"), event("owner", kind="dm", author="1000001", conversation="owner")))
    run.engine.run(NOW)
    main, second, first = prompts(run.provider)
    assert "owner marker" in first and "own marker" not in first
    assert "own marker" in second and "owner marker" not in second and "other marker" not in second
    assert all(marker not in main for marker in ("owner marker", "own marker", "other marker"))


def test_memory_tools_can_read_search_and_list_private_in_main_but_soul_is_read_only(runtime: RuntimeFactory) -> None:
    run = runtime(backend=FakeMemory({"private/a.md": "secret-marker"}), script=[
        reply("memory_read", path="private/a.md"), reply("memory_search", query="secret", prefixes=["private/"]),
        reply("memory_list", prefix="private/"), reply("memory_write", path="public/soul.md", text="replace"), ChatResult(),
    ])
    run.engine.run(NOW)
    results = [json.loads(message["content"]) for message in run.provider.calls[-1][0] if message["role"] == "tool"]
    assert results[0]["data"] == "secret-marker"
    assert results[1]["data"] == [{"path": "private/a.md", "text": "secret-marker"}]
    assert results[2]["data"] == ["private/a.md"]
    assert [item["error"] for item in results] == [False, False, False, True]
    assert not run.backend.writes


@pytest.mark.parametrize("layer", ["backend", "session"])
def test_memory_search_filters_individual_hits_and_keeps_valid_results(runtime: RuntimeFactory,
                                                                       monkeypatch: pytest.MonkeyPatch,
                                                                       caplog: pytest.LogCaptureFixture,
                                                                       layer: str) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(script=[reply("memory_search", query="example"), ChatResult()])

    def leaky_search(query: str, prefixes: list[str]) -> list[MemoryHit]:
        return [MemoryHit("private/secret.md", "private-hit-marker"),
                MemoryHit("public/../private/secret.md", "invalid-hit-marker"),
                MemoryHit("users/x-1000003/a.md", "other-user-marker"),
                MemoryHit("public/a.md", "valid example")]

    monkeypatch.setattr(run.backend if layer == "backend" else run.memory, "search", leaky_search)
    run.engine.run(NOW)
    result = json.loads(run.provider.calls[1][0][-1]["content"])
    assert not result["error"]
    assert [hit["path"] for hit in result["data"]] == ["private/secret.md", "users/x-1000003/a.md", "public/a.md"]
    assert caplog.text.count("action=memory_hit_filtered") == 1
    exposed = json.dumps(run.provider.calls, default=str) + caplog.text
    assert "invalid-hit-marker" not in exposed
    assert "private-hit-marker" in exposed and "other-user-marker" in exposed


def test_empty_guard_chain_allows_and_block_reason_returns_to_model(runtime: RuntimeFactory) -> None:
    allowed = runtime(script=[reply("x_post", text="example"), ChatResult()])
    allowed.engine.run(NOW)
    assert len(allowed.adapter.executed) == 1
    blocked = runtime(script=[reply("x_post", text="blocked-example"), ChatResult()], guards=[ExampleGuard()],
                      data_dir=allowed.data_dir.parent / "blocked")
    blocked.engine.run(NOW)
    assert not blocked.adapter.executed
    assert blocked.engine.budget.remaining(NOW) == 5
    assert "Example guard rejected this text" in json.dumps(blocked.provider.calls[1][0])


def test_stopped_target_does_not_execute_or_charge(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(),), script=[reply("x_repost", target_id="e1"), ChatResult()])
    run.engine.backoff.apply(BackoffSignal("permanent", "e1"), "x", NOW)
    run.engine.run(NOW)
    assert not run.adapter.executed
    assert run.engine.budget.remaining(NOW) == 5


def test_target_rejection_stops_only_that_target_and_keeps_other_actions_available(runtime: RuntimeFactory) -> None:
    adapter = FakeAdapter(polls=[PollResult((event("e1"), event("e2")))], write_price=0.2,
                          results=[OSError("Simulated target rejection"), ToolResult({"ok": True})],
                          signal=BackoffSignal("permanent", "e1"))
    calls = (ToolCall("a", "x_repost", {"target_id": "e1"}), ToolCall("b", "x_repost", {"target_id": "e1"}),
             ToolCall("c", "x_repost", {"target_id": "e2"}))
    run = runtime(adapter=adapter, script=[ChatResult(tool_calls=calls), ChatResult()])
    run.engine.run(NOW)
    assert [call.arguments["target_id"] for call, _ in adapter.executed] == ["e1", "e2"]
    assert not run.store.data["attempts"]
    assert run.store.data["platform_spend"]["2026-12"]["spent"]["x_repost"] == "0.4"
    assert not run.engine.backoff.paused(NOW)


def test_poll_and_timeline_read_costs_are_accounted(runtime: RuntimeFactory) -> None:
    adapter = FakeAdapter(poll_price=0.1, read_price=0.2)
    run = runtime(adapter=adapter, script=[reply("x_timeline"), ChatResult()])
    run.engine.run(NOW)
    assert run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"] == "0.1"
    assert run.store.data["platform_spend"]["2026-12"]["spent"]["x_timeline"] == "0.2"


def test_platform_costs_do_not_stop_heartbeat_at_combined_total(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    provider = FakeProvider([ChatResult(tool_calls=(ToolCall("c", "x_post", {"text": "example"}),), cost_usd=0.4),
                             ChatResult(cost_usd=0), ChatResult(cost_usd=0.6)], estimate=0.4)
    adapter = FakeAdapter(write_price=0.6)
    run = runtime(settings=replace(config, usd_per_month=1), provider=provider, adapter=adapter)
    run.engine.run(NOW)
    assert len(adapter.executed) == 1
    assert run.engine.budget.current(NOW)["spent"] == {"model": "0.4"}
    assert run.engine.budget.remaining(NOW) == run.engine.budget.limit.__class__("0.6")
    run.engine.run(NOW + timedelta(minutes=10))
    assert len(provider.calls) == 3
    assert len(adapter.polled) == 2
    assert run.engine.budget.exhausted(NOW)
    run.engine.run(NOW + timedelta(minutes=20))
    assert len(provider.calls) == 3 and len(adapter.polled) == 2


def test_insufficient_provider_reservation_preserves_event(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    run = runtime(settings=replace(config, usd_per_month=1), provider=FakeProvider(estimate=2), events=(event(),))
    run.engine.run(NOW)
    assert not run.provider.calls
    assert len(run.store.data["pending"]) == 1


def test_platform_estimate_exceeding_allowance_still_executes(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    adapter = FakeAdapter(write_price=2)
    run = runtime(settings=replace(config, usd_per_month=1), adapter=adapter, script=[reply("x_post", text="example")])
    limits = run.engine.run(NOW)
    assert not limits.blocked and not limits.budget_blocked
    assert len(adapter.executed) == 1
    assert run.engine.budget.remaining(NOW) == 1


def test_provider_errors_do_not_print_exception_or_secret(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(script=[RuntimeError("fictional-secret-marker")], events=(event(),))
    run.engine.run(NOW)
    assert "fictional-secret-marker" not in caplog.text
    assert len(run.store.data["pending"]) == 1

