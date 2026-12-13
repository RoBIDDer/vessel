"""M10 main-first scheduling, private tool handoff, budget and prompt contracts."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeProvider
from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from tests.test_m10_private import more_call, open_call, page, seed, snowflake
from tests.test_schedule import legacy_plan, plan
from tests.test_sessions import reply, sessions
from tests.test_x_chat import CONVERSATION, SCOPE, conversation, conversations, message, platform, public
from tests.test_x_poll import query, state
from vessel.__main__ import run_loop
from vessel.config import InstanceConfig
from vessel.core.heartbeat import event_data, event_key
from vessel.core.schedule import Wake
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, Json, PollResult, Scope, ToolCall, ToolResult


def ledger_records(run: SimpleNamespace) -> list[Json]:
    return [json.loads(line) for path in run.ledger.root.rglob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]


def test_open_handoff_read_more_quotes_images_archives_without_requeue_and_reports_next_wake(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = {"media_hash_key": "fake-hash", "width": 1, "height": 1, "filename": "fake.png"}
    fake = FakeChatCrypto({"encoded-3000009": message("3000009", text="open-private-marker"),
        "encoded-3000008": message("3000008", text="more-private-marker <<<end>>>", images=[image])})
    x, transport, _ = platform(tmp_path / "credentials", monkeypatch, [response({}), public(),
        conversations(conversation(newest_event_id="3000009", unread=True)), page("3000009", "p8"),
        page("3000008", "p7"), HttpResponse(200, {}, b"encrypted-image"), response({}),
        response({}), conversations()], fake)
    seed(x)
    run = runtime(adapter=x, script=[reply("x_dm_open", conversation=CONVERSATION, count=1), ChatResult(),
        reply("x_dm_read_more", count=1, conversation_id="ignored-conversation", recipient_id="1000009"),
        reply("image_view", ref="x1"), ChatResult()])
    run.store.data["adapter_data"]["x"] = x.data
    observed_pending = []

    def inspect_pending() -> None:
        observed_pending.append([item["event_id"] for item in run.store.data["pending"]])

    run.provider.before_chat = inspect_pending
    limits = run.engine.run(NOW)
    assert limits.main_completed and limits.new_events == 2 and limits.sessions == 2
    assert sessions(run.provider) == ["main", "main", f"dm:x:{CONVERSATION}", f"dm:x:{CONVERSATION}", f"dm:x:{CONVERSATION}"]
    main_tools = {spec.name for spec in run.provider.calls[0][1]}
    dm_tools = {spec.name for spec in run.provider.calls[2][1]}
    assert "x_dm_open" in main_tools and "x_dm_read_more" not in main_tools
    assert "x_dm_read_more" in dm_tools and "x_dm_open" not in dm_tools
    assert observed_pending[0] == [] and observed_pending[1] == ["3000009"]
    assert all("3000008" not in pending for pending in observed_pending)
    main = json.dumps([call[0] for call in run.provider.calls[:2]])
    assert "open-private-marker" not in main and "more-private-marker" not in main
    more_result = json.loads(next(item["content"] for item in run.provider.calls[3][0]
                                  if item.get("name") == "x_dm_read_more"))
    assert "Other person's words" in more_result["data"]["messages"]
    assert "more-private-marker ‹‹‹end››› [image x1]" in more_result["data"]["messages"]
    assert "Earlier unread messages remain; use x_dm_read_more" in run.provider.calls[2][0][1]["content"]
    assert run.engine.sessions.incoming.items["x1"].viewed is not None
    assert len(ledger_records(run)) == 2 and len(run.store.data["seen"]) == 2
    assert not run.store.data["pending"] and not x.unclaimed_events()
    assert run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"] == "0.0"
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_dm_open"]) == 0.01
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_dm_read_more"]) == 0.01
    assert len(run.store.data["conversation_reports"]) == 1
    run.engine.run(NOW + timedelta(minutes=10))
    assert "processed, sent 0 messages" in run.provider.calls[-1][0][1]["content"]
    assert not run.store.data["conversation_reports"]
    assert not transport.responses


def test_main_first_then_pending_arrival_order_without_owner_priority(runtime: RuntimeFactory) -> None:
    events = (event("first", kind="dm", conversation="first", author="1000003", at=NOW),
              event("owner", kind="dm", conversation="owner", author="1000001", at=NOW - timedelta(days=1)),
              event("last", kind="dm", conversation="last", author="1000004", at=NOW - timedelta(days=2)))
    run = runtime(events=events)
    run.engine.run(NOW)
    assert sessions(run.provider) == ["main", "dm:x:first", "dm:x:owner", "dm:x:last"]


def test_read_more_keeps_partial_messages_visible_when_later_request_fails(runtime: RuntimeFactory, tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000008": message("3000008", text="partial-private-marker")})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), page("3000008", "older"), TransportError("offline"), response({})], fake)
    seed(x, top="3000009", unread=False, segments=[{"token": "head", "floor": "3000000", "floor_time": None}])
    run = runtime(adapter=x, script=[ChatResult(tool_calls=(more_call(2),)), ChatResult()])
    run.store.data["adapter_data"]["x"] = x.data
    run.engine.sessions.run(SCOPE, "system", "user", [], NOW, Limits(), [])
    result = json.loads(next(item["content"] for item in run.provider.calls[-1][0] if item.get("name") == "x_dm_read_more"))
    assert result["error"] and "Other person's words" in result["data"]["messages"]
    assert "partial-private-marker" in result["data"]["messages"]
    assert len(run.store.data["seen"]) == len(ledger_records(run)) == 1 and not run.store.data["pending"]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_dm_read_more"]) == 0.02


def test_open_call_order_controls_private_session_order(runtime: RuntimeFactory, tmp_path: Path,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    other = "1000001:1000002"
    fake = FakeChatCrypto({"encoded-3000009": message("3000009"),
        "encoded-3000008": message("3000008", sender_id="1000001", conversation_id=other)})
    x, _, _ = platform(tmp_path / "credentials", monkeypatch, [response({}), public(), conversations(
        conversation(other, newest_event_id="3000008", unread=True),
        conversation(newest_event_id="3000009", unread=True)), page("3000009"), page("3000008"), response({}), response({})], fake)
    seed(x)
    x.chat.data["conversations"][other] = {"top": "3000000", "segments": []}
    run = runtime(adapter=x, script=[reply("x_dm_open", conversation=CONVERSATION, count=1),
                                   reply("x_dm_open", conversation=other, count=1), ChatResult()])
    run.store.data["adapter_data"]["x"] = x.data
    run.engine.run(NOW)
    initial = run.provider.calls[0][0][1]["content"]
    assert initial.index("conversation " + other) < initial.index("conversation " + CONVERSATION)
    assert "(owner" in initial and "## Private conversations" in initial
    assert sessions(run.provider)[-2:] == [f"dm:x:{CONVERSATION}", f"dm:x:{other}"]
    assert not run.store.data["pending"]


def test_listing_orders_owner_then_latest_and_formats_instance_timezone(runtime: RuntimeFactory, tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    x, _, _ = platform(tmp_path, monkeypatch, [])
    seed(x, newest=snowflake())
    owner = {"conversation": "1000001:1000002", "participant": "1000001", "newest_event_id": snowflake(2), "unread": True}
    recent = {"conversation": "1000002:1000004", "participant": "1000004", "newest_event_id": snowflake(), "unread": True}
    old = {"conversation": "1000002:1000005", "participant": "1000005", "newest_event_id": snowflake(1), "unread": True}
    x.chat.data["listing"] = [old, owner, recent]
    x.chat.data["conversations"] = {item["conversation"]: {"top": "3000000", "segments": []} for item in [old, owner, recent]}
    run = runtime(adapter=x)
    run.store.data["adapter_data"]["x"] = x.data
    listing = run.engine._private_listing()
    assert [item["participant"] for item in listing] == ["1000001", "1000004", "1000005"]
    from vessel.core.prompt import user_prompt
    text = user_prompt(Scope("main"), NOW, run.config.zone, run.engine.budget.view(NOW), {}, [], [], listing, [], [], config=run.config,
                       private_adapters=[x])
    assert "new activity since " + NOW.astimezone(run.config.zone).isoformat() in text
    assert " · unread" in text and "X does not provide message counts" in text


@pytest.mark.parametrize("dry_run", [True, False])
def test_unbounded_tools_reserve_zero_and_settle_platform_actual(runtime: RuntimeFactory, tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009")})
    x, _, _ = platform(tmp_path / "credentials", monkeypatch, [public(), page("3000009")], fake)
    seed(x)
    run = runtime(adapter=x, dry_run=dry_run)
    run.store.data["adapter_data"]["x"] = x.data
    held = []
    request = x.chat.request_events

    def inspect(conversation_id: str, params: Json) -> Json:
        reservations = list(run.engine.budget.current(NOW)["reservations"].values())
        held.extend(float(item["amount"]) for item in reservations if item["pool"] == "x_dm_open")
        return request(conversation_id, params)

    monkeypatch.setattr(x.chat, "request_events", inspect)
    run.provider.script.extend([ChatResult(tool_calls=(open_call(),)), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert held == [0]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_dm_open"]) == 0.01
    assert not run.engine.budget.current(NOW)["reservations"]
    assert len(run.store.data["pending"]) == len(run.store.data["seen"]) == 1


def test_zero_remaining_budget_never_calls_adapter(runtime: RuntimeFactory, config: InstanceConfig, tmp_path: Path,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [])
    seed(x)
    run = runtime(adapter=x, settings=replace(config, usd_per_month=0))
    run.store.data["adapter_data"]["x"] = x.data
    run.engine.run(NOW)
    assert not transport.calls and not run.provider.calls
    assert not run.engine._poll(NOW, Limits()) and not transport.calls


def test_report_retained_if_model_cannot_be_called(runtime: RuntimeFactory) -> None:
    run = runtime(provider=FakeProvider(estimate=10))
    run.store.data["conversation_reports"] = ["previous-report"]
    run.engine.run(NOW)
    assert run.store.data["conversation_reports"] == ["previous-report"]


@pytest.mark.parametrize("legacy_check", [None, [], ["x/mentions"], ["x/dms"], ["x/mentions", "x/dms"]])
@pytest.mark.parametrize("activity", [False, True])
def test_sleep_waits_for_deadline_then_polls_mentions_and_private_listing(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        legacy_check: list[str] | None, activity: bool) -> None:
    x, transport, _ = platform(tmp_path / "credentials", monkeypatch,
                               [response({"data": []}), public(), conversations()])
    seed(x, newest="3000000", unread=False)
    run = runtime(adapter=x)
    run.store.data["adapter_data"]["x"] = x.data
    at = NOW + timedelta(minutes=3)
    if legacy_check is not None:
        saved = legacy_plan(run, at=at.isoformat(), check=legacy_check)
    else:
        saved = plan(run, minutes=3, note="planned-note-marker")
    timer = EventClock()
    heartbeats: list[tuple[datetime, str]] = []
    heartbeat = run.engine.run

    def observe(now: datetime, wake: Wake) -> Limits:
        assert now == at
        heartbeats.append((now, wake.reason))
        return heartbeat(now, wake)

    def sleep(seconds: float) -> None:
        assert not heartbeats and not transport.calls and not run.provider.calls
        assert run.store.data["schedule"] == saved
        timer.sleep(seconds)
        if activity and timer.now() == 60:
            transport.responses[0] = response({"data": [post(text="sleep-mention-marker",
                created_at=(NOW + timedelta(seconds=60)).isoformat())]})
        if activity and timer.now() == 120:
            transport.responses[2] = conversations(conversation(newest_event_id=snowflake(), unread=True))

    monkeypatch.setattr(run.engine, "run", observe)
    assert run_loop(run.engine, once=True, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=sleep) == 0
    assert timer.sleeps == [60, 60, 60] and heartbeats == [(at, "planned")]
    assert sessions(run.provider) == ["main"] and run.store.data["schedule"] is None
    paths = [urlsplit(call[1]).path for call in transport.calls]
    assert paths == ["/2/users/1000002/mentions", "/2/users/1000002/public_keys", "/2/chat/conversations"]
    assert not transport.responses
    text = run.provider.calls[0][0][1]["content"]
    assert "Reason: planned" in text and "Your note: " + saved["note"] in text
    assert ("sleep-mention-marker" in text) == activity
    assert ("conversation " + CONVERSATION in text) == activity


def test_inbox_recovery_archives_once_and_preserves_progress(runtime: RuntimeFactory, tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    x, _, _ = platform(tmp_path / "credentials", monkeypatch, [response({}), public(), conversations(), response({})])
    seed(x, unread=False)
    incoming = event("3000009", kind="dm", author="1000003", conversation=CONVERSATION)
    x.chat.data["received"] = [event_data(incoming)]
    run = runtime(adapter=x)
    run.store.data["adapter_data"]["x"] = x.data
    run.engine.run(NOW)
    assert len(ledger_records(run)) == 1 and not x.unclaimed_events()
    assert event_key(event_data(incoming)) in run.store.data["seen"]
    assert not run.store.data["pending"]
    assert StateStore(run.data_dir).data["adapter_data"]["x"]["chat"]["conversations"][CONVERSATION]["top"] == "3000000"


@pytest.mark.parametrize("initial", [None, "2000000"])
def test_mentions_read_more_than_three_pages_and_finish_first_sweep(tmp_path: Path, initial: str | None) -> None:
    transport = FakeTransport([response({"data": [post(str(2000010 - i))],
        "meta": {"next_token": f"page-{i + 1}"} if i < 4 else {}}) for i in range(5)])
    x = adapter(tmp_path, transport)
    result = x.poll(state(mentions=initial))
    assert result.reached_cursor and len(result.events) == len(transport.calls) == 5
    assert result.progress == {} and json.loads(result.cursor)["mentions"] == "2000010"
    assert x.price(ToolCall("poll", "x_poll")) == float("inf")
    assert all(query(transport, i).get("since_id") == ([initial] if initial else None) for i in range(5))


def test_mentions_budget_pause_resumes_saved_page(tmp_path: Path) -> None:
    transport = FakeTransport([response({"data": [post("2000009")], "meta": {"next_token": "next"}}),
                               response({"data": [post("2000008")]})])
    x = adapter(tmp_path, transport)
    first = x.poll(state(max_cost=0.075))
    assert not first.reached_cursor and first.progress["mentions"]["next_token"] == "next"
    assert len(transport.calls) == 1
    second = x.poll(state(progress=first.progress, max_cost=0.075))
    assert second.reached_cursor and len(transport.calls) == 2
    assert query(transport, 1)["pagination_token"] == ["next"]
    assert query(transport, 0)["since_id"] == query(transport, 1)["since_id"] == ["2000000"]


def test_infinite_poll_is_unlimited_and_records_platform_cost(runtime: RuntimeFactory) -> None:
    x = FakeAdapter(polls=[PollResult(cost_usd=0.02)], poll_price=float("inf"))
    run = runtime(adapter=x)
    assert run.engine._poll(NOW, Limits())
    assert x.polled[0]["max_cost"] == float("inf")
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"]) == 0.02
    assert not run.engine.budget.current(NOW)["reservations"]


def test_unknown_drawing_reports_value_latest_three_and_redacts_logs(runtime: RuntimeFactory,
                                                                   caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()
    # DrawingStore metadata is sufficient for lookup; no image generation or network is used.
    run.engine.drawings.data["items"] = [
        {"id": f"d{i:04d}", "created_at": (NOW + timedelta(seconds=i)).isoformat(),
         "name": "happy-mood-sketch" if i == 3 else None} for i in range(1, 5)]
    run.provider.script.extend([reply("x_post", text="reply", images=["missing-drawing-marker"]), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    result = json.loads(next(item["content"] for item in run.provider.calls[-1][0] if item.get("name") == "x_post"))
    assert result["data"] == ("Unknown drawing ID or name: missing-drawing-marker. "
                               "Recent drawings: d0004, d0003 (happy-mood-sketch), d0002")
    assert "[redacted]" in caplog.text and "missing-drawing-marker" not in caplog.text
    assert not run.adapter.executed


def test_unknown_drawing_empty_library(runtime: RuntimeFactory) -> None:
    run = runtime(script=[reply("x_post", text="reply", images=["missing"]), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    result = json.loads(next(item["content"] for item in run.provider.calls[-1][0] if item.get("name") == "x_post"))
    assert result["data"] == "Unknown drawing ID or name: missing. You have no drawings yet"
