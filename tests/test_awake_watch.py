"""Offline message watches, durable activity markers and early wake handoff."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter
from tests.fakes.browser import FakeBrowserDriver, mentions, platform
from tests.fakes.clock import EventClock
from tests.fakes.groups import GROUP
from tests.fakes.telegram import PERSON, adapter, ok, update
from tests.fakes.telegram_groups import BOT, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.fakes.transport import FakeTransport, response
from tests.test_m10_private import seed
from tests.test_sessions import prompts, reply
from tests.test_x_browser_chat import inbox, listing, row, thread
from tests.test_x_chat import CONVERSATION, conversation, conversations, platform as api_platform, public
from vessel.__main__ import run_loop
from vessel.config import InstanceConfig
from vessel.core.heartbeat import Heartbeat, event_data, event_key
from vessel.core.schedule import Wake, planned_wake, set_plan, wake_text
from vessel.core.state import StateStore
from vessel.types import BackoffSignal, ChatResult, Json, PollResult

MINUTE = timedelta(minutes=1)
OLD = {"conversation": "c1", "participant": "1000002", "newest_at": NOW.isoformat(),
       "unread_count": 2, "newest_event_id": "9", "unread": False}


def stay_awake(minutes: int = 30) -> ChatResult:
    return reply("next_wake", minutes=minutes, sleep=False, note="private-note-marker")


def begin(run: SimpleNamespace) -> Wake:
    assert run.engine.run(NOW).main_completed
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat)
    assert wake.reason == "planned" and wake.plan and wake.plan["sleep"] is False
    return wake


def test_awake_plan_result_private_markers_and_recap(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    item = {**OLD, "display_name": "private-name-marker", "preview": "private-preview-marker"}
    run = runtime(adapter=FakeAdapter(listing=[item]), script=[stay_awake(), ChatResult()])
    wake = begin(run)
    saved = StateStore(run.data_dir).data["schedule"]
    assert saved == wake.plan
    assert saved["baseline"] == {"x": {"pending": [], "groups": {}, "private": {
        "c1": {"unread_count": 2, "newest_event_id": "9", "newest_at": NOW.isoformat(), "unread": False}}}}
    assert run.engine.last_watched == {"x": NOW}
    assert run.engine.watch(NOW, wake) is None and len(run.adapter.polled) == 1
    result = json.loads(run.provider.calls[1][0][-1]["content"])["data"]
    assert result == "Staying awake until 2026-12-04 14:30 (Asia/Shanghai); new messages will wake you early."
    assert "action=next_wake_set sleep=false" in caplog.text and "private-note-marker" not in caplog.text
    assert wake_text(wake, run.config.zone) == (
        "Reason: planned (the time you chose has arrived)\n"
        "You chose at 2026-12-04 14:00 to stay awake until 2026-12-04 14:30.\n"
        "Your note: private-note-marker")
    assert wake_text(Wake(NOW, "message"), run.config.zone) == (
        "Reason: message (new activity arrived while you were awake)")


def test_baseline_after_both_child_sessions_before_mirror(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = GroupTransport([[update(1), update(2, item=group_message(2))]])
    telegram = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        stay_awake(), reply("telegram_dm_open", conversation=PERSON), reply("telegram_group_open", group=GROUP),
        ChatResult(), ChatResult(), ChatResult()])
    finished = NOW + timedelta(seconds=37)
    run.engine.clock = lambda: finished
    mirrored: list[Json] = []

    def sync(now: datetime) -> None:
        mirrored.append(StateStore(run.data_dir).data["schedule"])

    run.engine.mirror = SimpleNamespace(sync=sync)
    wake = begin(run)
    assert "private-body-1" in prompts(run.provider)[-2] and "group-body-marker" in prompts(run.provider)[-1]
    assert mirrored == [wake.plan]
    assert mirrored[0]["baseline"]["telegram"] == {"pending": [], "private": {}, "groups": {}}
    assert run.engine.last_watched == {"telegram": finished}
    assert run.engine.next_watch_at(finished, wake) == finished + MINUTE


def test_mention_handoff_polls_only_unchecked_platforms_and_counts_once(
        runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    x = FakeAdapter(polls=[PollResult(), PollResult((event(),), cursor="new", cost_usd=0.25)])
    telegram = FakeAdapter("telegram", watch_minutes=5)
    other = FakeAdapter("other")
    run = runtime(adapters={"x": x, "telegram": telegram, "other": other}, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    now = NOW + MINUTE
    early = run.engine.watch(now, wake)
    assert early == Wake(now, "message", wake.plan, ("x",))
    assert "action=watch_triggered platforms=x" in caplog.text
    assert len(x.polled) == len(other.polled) == 2 and len(telegram.polled) == 1
    assert len(run.provider.calls) == 2
    saved = StateStore(run.data_dir).data
    assert saved["cursors"]["x"] == "new" and saved["pending"] == [event_data(event())]
    assert event_key(saved["pending"][0]) in saved["seen"]
    archive = run.ledger.root / "public" / "2026-12-04.jsonl"
    assert json.loads(archive.read_text(encoding="utf-8"))["payload"]["event_id"] == "e1"
    result = run.engine.run(now, early)
    assert result.main_completed and result.new_events == 1 and not run.store.data["pending"]
    assert len(x.polled) == len(other.polled) == len(telegram.polled) == 2
    assert run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"] == "0.25"
    assert "Reason: message (new activity arrived on X while you were awake)" in prompts(run.provider)[-1]
    assert "public example" in prompts(run.provider)[-1] and not run.engine.last_watched
    assert run.engine.run(now + MINUTE).new_events == 0
    assert len(x.polled) == len(other.polled) == len(telegram.polled) == 3


def test_all_triggering_labels_and_failed_poll_is_retried(runtime: RuntimeFactory) -> None:
    telegram = FakeAdapter("telegram", label="Telegram", polls=[PollResult(), PollResult((event(platform="telegram"),))])
    x = FakeAdapter(polls=[PollResult(), PollResult((event(),))])
    failed = FakeAdapter("other", polls=[PollResult(), RuntimeError("offline"), PollResult()])
    run = runtime(adapters={"telegram": telegram, "other": failed, "x": x}, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    early = run.engine.watch(NOW + MINUTE, wake)
    assert early and early.platforms == ("telegram", "x")
    assert run.engine.run(early.at, early).new_events == 2
    assert len(telegram.polled) == len(x.polled) == 2 and len(failed.polled) == 3
    assert "new activity arrived on Telegram, X while you were awake" in prompts(run.provider)[-1]


def test_x_api_new_event_id_wakes_without_fetching_bodies_or_repolling(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old = conversations(conversation(newest_event_id="3000009", unread=True))
    new = conversations(conversation(newest_event_id="3000010", unread=True))
    x, transport, _ = api_platform(tmp_path / "credentials", monkeypatch, [
        response({}), public(), old, response({}), old, response({}), new])
    seed(x)
    run = runtime(adapter=x, script=[stay_awake(), ChatResult()])
    run.store.data["adapter_data"]["x"] = x.data
    wake = begin(run)
    assert "conversation " + CONVERSATION in prompts(run.provider)[0]
    assert run.engine.watch(NOW + 10 * MINUTE, wake) is None
    early = run.engine.watch(NOW + 20 * MINUTE, wake)
    assert early and early.platforms == ("x",)
    assert run.engine.run(early.at, early).main_completed
    assert len(transport.calls) == 7 and not transport.responses
    assert all("/events" not in call[1] for call in transport.calls)
    assert "conversation " + CONVERSATION in prompts(run.provider)[-1]


def test_telegram_dm_interrupts_loop_without_double_collection(runtime: RuntimeFactory, tmp_path: Path) -> None:
    # Startup collection, startup poll, first quiet watch, then an update and its confirmation.
    transport = FakeTransport([ok([]), ok([]), ok([]), ok([update()]), ok([])])
    telegram = adapter(tmp_path / "runtime", transport)
    telegram.collect_minutes = 1
    x = FakeAdapter(watch_minutes=10)
    run = runtime(adapters={"telegram": telegram, "x": x}, script=[stay_awake(), ChatResult(), ChatResult()])
    timer = EventClock()

    def sleep(seconds: float) -> None:
        assert len(run.provider.calls) == 2 and len(x.polled) == 1
        assert len(transport.calls) == 2 + len(timer.sleeps) and timer.now() < 120
        timer.sleep(seconds)

    assert run_loop(run.engine, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=sleep,
                    should_stop=lambda: len(run.provider.calls) >= 3) == 0
    assert timer.sleeps == [60, 60] and len(x.polled) == 2
    assert len(transport.calls) == 5 and not transport.responses
    assert transport.body()["offset"] == 2 and run.engine.last_collected["telegram"] == NOW + 2 * MINUTE
    text = prompts(run.provider)[-1]
    assert "Reason: message (new activity arrived on Telegram while you were awake)" in text
    assert "1 unread" in text and "private-body" not in text


def test_independent_poll_intervals(runtime: RuntimeFactory) -> None:
    telegram = FakeAdapter("telegram", collector=lambda now: None)
    x = FakeAdapter(watch_minutes=10)
    run = runtime(adapters={"telegram": telegram, "x": x}, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    for minute in range(1, 11):
        now = NOW + minute * MINUTE
        assert run.engine.next_watch_at(now - MINUTE, wake) == now
        assert run.engine.watch(now, wake) is None
        run.engine.collect(now)
        assert len(telegram.polled) == minute + 1 and len(x.polled) == 1 + minute // 10
    assert not telegram.collected and len(run.provider.calls) == 2


@pytest.mark.parametrize("change", [
    {"unread_count": 3}, {"newest_event_id": "10"}, {"newest_at": (NOW + MINUTE).isoformat()},
    {"unread": True}, {"conversation": "c2"},
])
def test_ignored_private_listing_only_wakes_on_progress(runtime: RuntimeFactory, change: Json) -> None:
    bot = FakeAdapter(streams=(), listing=[OLD])
    run = runtime(adapter=bot, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    assert "conversation c1" in prompts(run.provider)[0]
    assert run.engine.watch(NOW + MINUTE, wake) is None
    bot.listing = [{**OLD, "unread_count": 1, "newest_event_id": "8", "newest_at": (NOW - MINUTE).isoformat()}]
    assert run.engine.watch(NOW + 2 * MINUTE, wake) is None
    bot.listing = []
    assert run.engine.watch(NOW + 3 * MINUTE, wake) is None
    bot.listing = [OLD]
    assert run.engine.watch(NOW + 4 * MINUTE, wake) is None
    bot.listing = [{**OLD, **change}]
    early = run.engine.watch(NOW + 5 * MINUTE, wake)
    assert early and early.platforms == ("x",) and len(run.provider.calls) == 2


def test_muted_group_ignores_chat_and_expiry_but_newer_mention_wakes(
        runtime: RuntimeFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    expiring = NOW - timedelta(days=7) + timedelta(seconds=30)
    transport = GroupTransport([[update(1, item=group_message(1, date=int(expiring.timestamp()))),
                                 update(2, item=group_message(2))]])
    telegram = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_group_mute", group=GROUP, muted=True), stay_awake(), ChatResult()])
    wake = begin(run)
    baseline = run.store.data["schedule"]["baseline"]["telegram"]
    assert baseline["groups"] == {GROUP: {"muted": True, "mentions": 2,
        "newest_mention_at": (NOW + timedelta(seconds=2)).isoformat()}}
    telegram.clock = lambda: NOW + MINUTE
    transport.pages.append([update(3, item=group_message(3, mention=False))])
    assert run.engine.watch(NOW + MINUTE, wake) is None
    assert telegram.group_listing()[0]["mentions"] == 1
    telegram.clock = lambda: NOW + 2 * MINUTE
    transport.pages.append([update(4, item=group_message(4))])
    early = run.engine.watch(NOW + 2 * MINUTE, wake)
    # Count has only returned to the baseline, but the newest mention advanced.
    assert telegram.group_listing()[0]["mentions"] == 2
    assert early and early.platforms == ("telegram",)
    run.engine.run(early.at, early)
    main = prompts(run.provider)[-1]
    assert "3 new messages · 2 @you" in main and " · muted" in main and "Reason: message" in main
    assert "group-body-marker" not in main
    for marker in ("Book club", "example_person", "Example Person", "group-body-marker", "group-context-3"):
        assert marker not in json.dumps(baseline) and marker not in caplog.text


def test_new_unmuted_group_wakes_on_ordinary_message_then_only_on_progress(
        runtime: RuntimeFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = GroupTransport()
    telegram = group_adapter(tmp_path / "runtime", transport, configured="all")
    run = runtime(adapters={"telegram": telegram}, script=[stay_awake(), ChatResult(), stay_awake(), ChatResult()])
    wake = begin(run)
    transport.pages.append([update(1, item=group_message(1, mention=False))])
    early = run.engine.watch(NOW + MINUTE, wake)
    assert early and early.reason == "message" and early.platforms == ("telegram",)
    run.engine.run(early.at, early)
    main = prompts(run.provider)[-1]
    assert "Reason: message" in main and "1 new message," in main and "group-context-1" not in main
    again = planned_wake(run.store.data, early.at, run.config.heartbeat)
    baseline = StateStore(run.data_dir).data["schedule"]["baseline"]
    assert baseline["telegram"]["groups"] == {GROUP: {"muted": False, "unread": 1, "mentions": 0,
        "newest_at": (NOW + timedelta(seconds=1)).isoformat(), "newest_mention_at": None}}
    assert run.engine.watch(early.at + MINUTE, again) is None
    transport.pages.append([update(2, item=group_message(2, mention=False, date=group_message(1)["date"]))])
    assert run.engine.watch(early.at + 2 * MINUTE, again) is not None
    for marker in ("Book club", "example_person", "Example Person", "group-context-1", "group-context-2"):
        assert marker not in json.dumps(baseline) and marker not in caplog.text


@pytest.mark.parametrize("kind", ["mention", "reply"])
def test_muted_group_first_mention_or_reply_wakes_after_ordinary_messages(
        runtime: RuntimeFactory, tmp_path: Path, kind: str) -> None:
    transport = GroupTransport()
    telegram = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        stay_awake(), reply("telegram_group_mute", group=GROUP, muted=True), ChatResult()])
    wake = begin(run)
    for i in (1, 2):
        transport.pages.append([update(i, item=group_message(i, mention=False))])
        assert run.engine.watch(NOW + i * MINUTE, wake) is None
        assert telegram.group_listing()[0]["unread"] == i
    item = group_message(3, mention=kind == "mention")
    if kind == "reply":
        item["reply_to_message"] = {"message_id": 9, "from": BOT, "text": "previous reply"}
    transport.pages.append([update(3, item=item)])
    early = run.engine.watch(NOW + 3 * MINUTE, wake)
    assert early and early.reason == "message" and early.platforms == ("telegram",)
    assert run.engine.run(early.at, early).main_completed
    main = prompts(run.provider)[-1]
    assert "3 new messages · 1 @you" in main and "Reason: message" in main and "previous reply" not in main


def test_unmute_after_setting_plan_rebuilds_baseline_before_restart(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = GroupTransport([[update(1, item=group_message(1, mention=False))]])
    telegram = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        stay_awake(), reply("telegram_group_mute", group=GROUP, muted=False), ChatResult()])
    run.store.data["adapter_data"]["telegram"] = {"muted_groups": [GROUP]}
    wake = begin(run)
    assert " · muted" in prompts(run.provider)[0] and wake.plan
    marker = wake.plan["baseline"]["telegram"]["groups"][GROUP]
    assert marker["unread"] == 1 and not marker["muted"]
    assert run.engine.watch(NOW + MINUTE, wake) is None
    resumed = runtime(data_dir=run.data_dir, adapters={"telegram": group_adapter(run.data_dir, transport)})
    plan = planned_wake(resumed.store.data, NOW + 2 * MINUTE, resumed.config.heartbeat, startup=True)
    assert plan == wake and resumed.engine.watch(NOW + 2 * MINUTE, plan) is None
    transport.pages.append([update(2, item=group_message(2, mention=False))])
    early = resumed.engine.watch(NOW + 3 * MINUTE, plan)
    assert early and early.reason == "message" and early.platforms == ("telegram",)


def test_sleep_collects_all_group_activity_without_interrupting(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = GroupTransport()
    telegram = group_adapter(tmp_path / "runtime", transport, configured=[GROUP, OTHER_GROUP])
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_group_mute", group=GROUP, muted=True), reply("next_wake", minutes=30, sleep=True), ChatResult()])
    run.engine.run(NOW)
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat)
    assert wake.plan and wake.plan["sleep"] and "baseline" not in wake.plan
    for i, mention in enumerate((False, True), 1):
        transport.pages.append([update(2 * i + index, item=group_message(i, group=identity, mention=mention))
                                for index, identity in enumerate((GROUP, OTHER_GROUP))])
        now = NOW + i * 10 * MINUTE
        run.engine.collect(now)
        assert {item["conversation"]: item["unread"] for item in telegram.group_listing()} == {GROUP: i, OTHER_GROUP: i}
        assert run.engine.next_watch_at(now, wake) is None and run.engine.watch(now, wake) is None
        assert len(run.provider.calls) == 3
    assert run.engine.run(wake.at, wake).main_completed
    main = prompts(run.provider)[-1]
    assert "Reason: planned" in main and main.count("2 new messages · 1 @you") == 2


@pytest.mark.parametrize("muted", [False, True])
def test_group_watch_compares_only_relevant_counters_and_timestamps(muted: bool) -> None:
    old = {"muted": muted, "unread": 4, "mentions": 2, "newest_at": NOW.isoformat(),
           "newest_mention_at": (NOW - MINUTE).isoformat()}
    before = {"groups": {GROUP: old}}

    def changed(**fields: object) -> bool:
        return Heartbeat._has_new_activity(before, {"groups": {GROUP: {**old, **fields}}})

    assert not Heartbeat._has_new_activity(before, {"groups": {}})
    assert not changed() and not changed(mentions=1, unread=1) and not changed(newest_mention_at=None)
    assert changed(unread=5) == (not muted)
    assert changed(newest_at=(NOW + MINUTE).isoformat()) == (not muted)
    assert changed(mentions=3) and changed(newest_mention_at=NOW.isoformat())
    assert not changed(newest_at="2026-12-04T14:00:00+08:00")
    assert Heartbeat._has_new_activity({"groups": {GROUP: {**old, "newest_mention_at": None}}}, before)


def test_legacy_mention_baseline_recognizes_the_same_message_after_upgrade() -> None:
    old = {"groups": {GROUP: {"mentions": 1, "newest_at": NOW.isoformat()}}}
    same = {"muted": False, "unread": 1, "mentions": 1,
            "newest_at": NOW.isoformat(), "newest_mention_at": NOW.isoformat()}
    assert not Heartbeat._has_new_activity(old, {"groups": {GROUP: same}})
    assert Heartbeat._has_new_activity(old, {"groups": {GROUP: {**same, "unread": 2}}})


@pytest.mark.parametrize("interval,expected", [(0.5, [30, 30, 30, 30]), (0.75, [45, 45, 30]), (3, [60, 60])])
def test_quiet_watch_waits_for_planned_wake(runtime: RuntimeFactory, interval: float, expected: list[int]) -> None:
    run = runtime(adapter=FakeAdapter(watch_minutes=interval), script=[stay_awake(2), ChatResult()])
    wake = begin(run)
    timer = EventClock()

    def sleep(seconds: float) -> None:
        assert len(run.provider.calls) == 2 and 0 < seconds <= 60
        timer.sleep(seconds)

    assert run_loop(run.engine, once=True, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=sleep) == 0
    assert timer.sleeps == expected and NOW + timedelta(seconds=timer.now()) == wake.at
    assert len(run.adapter.polled) == 2 + (len(expected) - 1 if interval < 1 else 0)
    assert len(run.provider.calls) == 3 and run.store.data["schedule"] is None
    assert "Reason: planned" in prompts(run.provider)[-1]
    assert "to stay awake until 2026-12-04 14:02." in prompts(run.provider)[-1]


def test_poll_time_is_included_in_the_next_wait(runtime: RuntimeFactory) -> None:
    timer = EventClock()

    class SlowAdapter(FakeAdapter):
        def poll(self, state: Json) -> PollResult:
            if self.polled:
                timer.at += 12
            return super().poll(state)

    run = runtime(adapter=SlowAdapter(watch_minutes=0.5), script=[stay_awake(1), ChatResult()])
    begin(run)
    assert run_loop(run.engine, once=True, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=timer.sleep) == 0
    assert timer.sleeps == [30, 18]
    assert "Reason: planned" in prompts(run.provider)[-1]


def test_sleep_collects_telegram_without_early_wake(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([ok([]), ok([update()]), ok([]), ok([])])
    telegram = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[reply("next_wake", minutes=2, sleep=True), ChatResult()])
    run.engine.run(NOW)
    assert "baseline" not in run.store.data["schedule"] and not run.engine.last_watched
    timer = EventClock()

    def sleep(seconds: float) -> None:
        assert telegram.private_listing() and len(run.provider.calls) == 2
        timer.sleep(seconds)

    assert run_loop(run.engine, once=True, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=sleep) == 0
    assert timer.sleeps == [60, 60] and len(transport.calls) == 4
    text = prompts(run.provider)[-1]
    assert "Reason: planned" in text and "You asked at" in text and "1 unread" in text


def test_one_paused_platform_and_read_only_adapter_do_not_stop_watch(runtime: RuntimeFactory) -> None:
    x = FakeAdapter()
    read_only = FakeAdapter("bilibili", streams=())
    telegram = FakeAdapter("telegram", polls=[PollResult(), PollResult((event(platform="telegram"),))])
    run = runtime(adapters={"x": x, "bilibili": read_only, "telegram": telegram}, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    assert set(run.store.data["schedule"]["baseline"]) == {"telegram", "x"}
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + 5 * MINUTE), "x", NOW)
    assert run.engine.next_watch_at(NOW, wake) == NOW + MINUTE
    early = run.engine.watch(NOW + MINUTE, wake)
    assert early and early.platforms == ("telegram",)
    assert len(x.polled) == len(read_only.polled) == 1 and len(telegram.polled) == 2


@pytest.mark.parametrize("mode", ["pause", "budget", "dry_run", "default", "startup", "pause_ended", "legacy", "sleep"])
def test_watch_and_deadline_gates(runtime: RuntimeFactory, config: InstanceConfig, mode: str) -> None:
    settings = replace(config, usd_per_month=0) if mode == "budget" else config
    run = runtime(settings=settings, events=(event(),), dry_run=mode == "dry_run")
    if mode == "pause":
        run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + MINUTE), "model", NOW)
    reason = mode if mode in {"default", "startup", "pause_ended"} else "planned"
    plan = {} if mode == "legacy" else {"sleep": mode == "sleep"}
    wake = Wake(NOW + 10 * MINUTE, reason, plan)
    assert run.engine.next_watch_at(NOW, wake) is None
    assert run.engine.watch(NOW, wake) is None
    assert not run.engine.last_watched and not run.adapter.polled and not run.provider.calls


@pytest.mark.parametrize("during_downtime", [True, False])
def test_restart_checks_immediately_against_persisted_baseline(runtime: RuntimeFactory, during_downtime: bool) -> None:
    run = runtime(adapter=FakeAdapter(listing=[OLD]), script=[stay_awake(), ChatResult()])
    original = begin(run)
    newer = {**OLD, "unread_count": 3}
    bot = FakeAdapter(listing=[newer if during_downtime else OLD], watch_minutes=10)
    resumed = runtime(data_dir=run.data_dir, adapter=bot)
    now = NOW + timedelta(seconds=20)
    wake = planned_wake(resumed.store.data, now, resumed.config.heartbeat, startup=True)
    assert wake == original and resumed.engine.next_watch_at(now, wake) == now
    early = resumed.engine.watch(now, wake)
    assert len(bot.polled) == 1 and not resumed.provider.calls
    if not during_downtime:
        assert early is None
        bot.listing = [newer]
        assert resumed.engine.watch(now + MINUTE, wake) is None
        early = resumed.engine.watch(now + 10 * MINUTE, wake)
    assert early and early.reason == "message" and early.platforms == ("x",)


@pytest.mark.parametrize("first_poll", [True, False])
def test_missing_baseline_is_saved_before_first_poll_and_old_pending_is_ignored(
        runtime: RuntimeFactory, first_poll: bool) -> None:
    old = event_data(event("old", text="pending-body-marker"))
    incoming = PollResult((event("new", kind="dm"),))
    bot = FakeAdapter(listing=[OLD], polls=[incoming] if first_poll else [PollResult(), incoming])
    run = runtime(adapter=bot)
    set_plan(run.store, {"minutes": 20, "sleep": False}, NOW, 60, run.config.zone)
    run.store.data.update(schedule_pending=False, pending=[old])
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat)
    early = run.engine.watch(NOW, wake)
    saved = StateStore(run.data_dir).data["schedule"]["baseline"]
    assert saved["x"]["pending"] == [event_key(old)] and "pending-body-marker" not in json.dumps(saved)
    if not first_poll:
        assert early is None
        early = run.engine.watch(NOW + MINUTE, wake)
    assert early and early.platforms == ("x",)
    assert StateStore(run.data_dir).data["schedule"]["baseline"] == saved


@pytest.mark.parametrize("timestamp", [None, "invalid", "2026-12-04T06:00:00"])
def test_browser_missing_time_stays_stable_and_preview_change_wakes(runtime: RuntimeFactory, timestamp: str | None) -> None:
    first = listing(preview="private-preview-marker")
    same = {**first, "newest_at": timestamp}
    changed = listing(preview="different-preview-marker")
    driver = FakeBrowserDriver([mentions(), inbox(first), inbox(), mentions(), inbox(same), inbox(),
                                mentions(), inbox(changed), inbox()])
    bot = platform(driver, max_operations_per_wake=3)
    assert bot.watch_minutes == 10
    run = runtime(adapter=bot, script=[stay_awake(), ChatResult()])
    wake = begin(run)
    digest = hashlib.sha256(b"private-preview-marker").hexdigest()
    assert bot.private_fingerprints() == {CONVERSATION: digest}
    assert "fingerprint" not in bot.private_listing()[0]
    baseline = run.store.data["schedule"]["baseline"]
    assert digest in json.dumps(baseline) and "private-preview-marker" not in json.dumps(baseline)
    bot.clock = lambda: NOW + 10 * MINUTE
    assert run.engine.watch(bot.clock(), wake) is None
    assert bot.private_listing()[0]["newest_at"] == NOW.isoformat() and len(driver.calls) == 6
    bot.clock = lambda: NOW + 20 * MINUTE
    early = run.engine.watch(bot.clock(), wake)
    assert early and early.platforms == ("x",) and len(driver.calls) == 9
    assert bot.private_fingerprints()[CONVERSATION] != digest
    assert run.engine.run(early.at, early).main_completed and len(driver.calls) == 9
    assert "different-preview-marker" not in prompts(run.provider)[-1]


def test_browser_fingerprint_alone_wakes_when_time_is_identical(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(), inbox(listing(newest_at=NOW.isoformat())), inbox(),
                                mentions(), inbox(listing(preview="changed", newest_at=NOW.isoformat())), inbox()])
    run = runtime(adapter=platform(driver), script=[stay_awake(), ChatResult()])
    wake = begin(run)
    assert run.engine.watch(NOW + 10 * MINUTE, wake) is not None


def test_browser_message_request_wakes_once_and_stays_private(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(), inbox(), inbox(), mentions(), inbox(), inbox(listing()),
                                thread(row(text="request-body-marker")), mentions(), inbox(), inbox(listing())])
    run = runtime(adapter=platform(driver), script=[stay_awake(), ChatResult(), stay_awake(), ChatResult(), ChatResult()])
    wake = begin(run)
    early = run.engine.watch(NOW + 10 * MINUTE, wake)
    assert early and early.platforms == ("x",)
    result = run.engine.run(early.at, early)
    assert result.sessions == 2 and result.new_events == 1 and len(driver.calls) == 7
    assert "request-body-marker" not in prompts(run.provider)[2] and "request-body-marker" in prompts(run.provider)[-1]
    again = planned_wake(run.store.data, early.at, run.config.heartbeat)
    assert run.engine.watch(early.at + 10 * MINUTE, again) is None
    assert not run.store.data["pending"] and len(driver.calls) == 10
