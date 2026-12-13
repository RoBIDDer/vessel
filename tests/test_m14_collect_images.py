"""Sleeping collection and Telegram photo contracts without a Telegram adapter."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter
from tests.fakes.clock import EventClock
from tests.test_sessions import reply
from vessel.__main__ import run_loop
from vessel.config import InstanceConfig
from vessel.core.heartbeat import event_data
from vessel.core.incoming import IncomingImages
from vessel.core.schedule import set_plan
from vessel.core.session import Limits
from vessel.memory.ov_sessions import capture_messages
from vessel.types import BackoffSignal, ChatResult, FetchedImage, Json, Scope, ToolCall

PNG = b"\x89PNG\r\n\x1a\nfictional image"
SOURCE = {"kind": "telegram_photo", "conversation_id": "ct", "event_id": "m1", "file_id": "fictional-file"}


@pytest.mark.parametrize("mode", ["normal", "platform_pause", "global_pause", "budget", "failure", "dry_run"])
def test_collect_intervals_continue_during_pauses_and_exhaustion_without_waking(
        runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture, mode: str) -> None:
    caplog.set_level(logging.INFO)

    def collect(now: datetime) -> None:
        assert telegram.data is run.store.data["adapter_data"]["telegram"]
        telegram.data["collected_at"] = now.isoformat()
        if mode == "failure":
            raise OSError("private collection failure")

    telegram = FakeAdapter("telegram", collector=collect, collect_minutes=2)
    x = FakeAdapter(collector=lambda now: None, collect_minutes=3)
    settings = replace(config, usd_per_month=0) if mode == "budget" else config
    run = runtime(settings=settings, adapters={"x": x, "telegram": telegram}, dry_run=mode == "dry_run")
    set_plan(run.store, {"minutes": 6, "note": "sleep plan"}, NOW, config.heartbeat.max_sleep_minutes, config.zone)
    if mode in {"platform_pause", "global_pause"}:
        platform = "telegram" if mode == "platform_pause" else "model"
        run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=10)), platform, NOW)
    before = json.dumps(run.store.data["backoff"], sort_keys=True)
    timer = EventClock()
    wakes: list[datetime] = []

    def wake(now: datetime, plan: object) -> None:
        wakes.append(now)

    def sleep(seconds: float) -> None:
        assert 0 < seconds <= 60 and not wakes and not run.provider.calls
        assert not x.polled and not telegram.polled
        timer.sleep(seconds)

    monkeypatch.setattr(run.engine, "run", wake)
    assert run_loop(run.engine, once=True, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=sleep) == 0
    if mode == "global_pause":
        minutes = 10
    elif mode == "budget":
        minutes = 0  # Existing exhausted-budget scheduling ignores a future plan on startup.
    else:
        minutes = 6
    assert wakes == [NOW + timedelta(minutes=minutes)]
    expected = [] if mode == "dry_run" else [NOW + timedelta(minutes=m) for m in range(0, minutes + 1, 2)]
    assert telegram.collected == expected
    assert x.collected == ([] if mode == "dry_run" else [NOW + timedelta(minutes=m) for m in range(0, minutes + 1, 3)])
    assert not run.provider.calls and not run.store.data["attempts"]
    assert json.dumps(run.store.data["backoff"], sort_keys=True) == before
    assert "private collection failure" not in caplog.text
    assert caplog.text.count("action=collect_failed platform=telegram") == (len(expected) if mode == "failure" else 0)
    assert "action=wake" not in caplog.text


def test_collect_with_no_allowance_and_all_platforms_paused_still_runs(runtime: RuntimeFactory,
                                                                    config: InstanceConfig) -> None:
    telegram = FakeAdapter("telegram", collector=lambda now: None, collect_minutes=1)
    run = runtime(settings=replace(config, usd_per_month=0), adapters={"telegram": telegram})
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "telegram", NOW)
    run.engine.collect(NOW)
    run.engine.collect(NOW + timedelta(seconds=59))
    assert telegram.collected == [NOW]
    run.engine.collect(NOW + timedelta(minutes=1))
    assert telegram.collected == [NOW, NOW + timedelta(minutes=1)]
    run.engine.collect(NOW + timedelta(seconds=61))
    assert len(telegram.collected) == 2 and not run.provider.calls and not telegram.polled


def test_exhausted_run_loop_collects_between_budget_checks(runtime: RuntimeFactory,
                                                         config: InstanceConfig) -> None:
    telegram = FakeAdapter("telegram", collector=lambda now: None, collect_minutes=1)
    run = runtime(settings=replace(config, usd_per_month=0), adapters={"telegram": telegram})
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "model", NOW)
    timer = EventClock()
    assert run_loop(run.engine, clock=lambda: NOW + timedelta(seconds=timer.now()), sleep=timer.sleep,
                    should_stop=lambda: timer.now() >= 240, jitter=lambda low, high: 1) == 0
    assert telegram.collected == [NOW + timedelta(minutes=m) for m in (0, 1, 2, 3)]
    assert not run.provider.calls and not telegram.polled
    assert timer.sleeps == [60, 60, 60, 60]


def test_collect_failure_does_not_skip_another_collector(runtime: RuntimeFactory) -> None:
    def fail(now: datetime) -> None:
        raise OSError("offline")

    x = FakeAdapter(collector=fail, collect_minutes=1)
    telegram = FakeAdapter("telegram", collector=lambda now: None, collect_minutes=1)
    run = runtime(adapters={"x": x, "telegram": telegram})
    run.engine.collect(NOW)
    run.engine.collect(NOW + timedelta(minutes=1))
    assert x.collected == telegram.collected == [NOW, NOW + timedelta(minutes=1)]
    assert not run.store.data["backoff"]


def test_photo_identity_uses_conversation_event_and_file_and_preserves_raw_sources() -> None:
    images = IncomingImages()
    first = images.register(SOURCE)
    assert first == "x1" and images.register({**SOURCE, "author_id": "2000002"}) == first
    for field in ("conversation_id", "event_id", "file_id"):
        assert images.register({**SOURCE, field: "other"}) != first
    assert ("telegram_photo", "ct", "m1", "fictional-file") in images.identities
    incoming = event_data(event("m1", platform="telegram", kind="dm", conversation="ct", author="2000002"))
    incoming["raw"] = {"media": [dict(SOURCE)]}
    prepared = IncomingImages()
    result = prepared.events([incoming])
    assert result[0]["raw"]["image_refs"] == ["x1"]
    assert prepared.items["x1"].source["author_id"] == "2000002"
    assert "author_id" not in incoming["raw"]["media"][0] and "image_refs" not in incoming["raw"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_photo_view_save_uses_viewed_bytes_and_private_card_source(
        runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    telegram = FakeAdapter("telegram")
    requests: list[tuple[Json, bool]] = []

    def fetch(source: Json, *, original: bool) -> FetchedImage:
        requests.append((source, original))
        return FetchedImage(PNG, "image/png", "photo", width=1, height=1)

    monkeypatch.setattr(telegram, "fetch_image", fetch, raising=False)
    run = runtime(adapters={"telegram": telegram}, dry_run=dry_run, script=[
        reply("image_view", ref="x1"), reply("sticker_save", ref="x1", name="wave",
            shows="A cat waves", use_when="Greeting someone"), ChatResult()])
    raw = event_data(event("m1", platform="telegram", kind="dm", conversation="ct", author="2000002"))
    raw["raw"] = {"media": [dict(SOURCE)]}
    run.engine.sessions.prepare_events([raw])
    scope = Scope("dm", "telegram", "ct", "2000002")
    outcome = run.engine.sessions.run(scope, "system", "private [image x1]", [], NOW, Limits(), [])
    assert outcome.completed and len(requests) == 1 and requests[0][1] is False
    assert requests[0][0]["author_id"] == "2000002"
    if dry_run:
        assert not run.engine.drawings.stickers()
    else:
        saved = run.engine.drawings.resolve("wave")
        assert run.engine.drawings.image(saved["id"]) == (PNG, "image/png")
        assert saved["source"] == {"kind": "telegram_photo", "author_id": "2000002", "date": "2026-12-04"}
        assert "Source: saved from a private message from telegram:2000002, 2026-12-04." in run.engine.drawings.card_text(saved["id"])
    captured = json.dumps(capture_messages(run.engine.sessions.recorded))
    assert "[image]" in captured and "[image x1]" not in captured and "[Image x1]" not in captured
    assert "fictional-file" not in captured and "base64" not in captured


def test_photo_must_be_viewed_before_saving(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    telegram = FakeAdapter("telegram")
    monkeypatch.setattr(telegram, "fetch_image", lambda source, *, original: pytest.fail("Must not fetch while saving"), raising=False)
    run = runtime(adapters={"telegram": telegram})
    run.engine.sessions.incoming.register({**SOURCE, "author_id": "2000002"})
    result = run.engine.sessions._core(ToolCall("save", "sticker_save", {
        "ref": "x1", "name": "wave", "shows": "A cat waves", "use_when": "Greeting"}),
        Scope("dm", "telegram", "ct", "2000002"), [], NOW)
    assert result.error and "View this image successfully" in result.data
    assert not run.engine.drawings.stickers()


def test_paused_platform_cannot_fetch_photos_but_can_save_viewed_private_bytes(
        runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    telegram = FakeAdapter("telegram", label="Telegram")
    monkeypatch.setattr(telegram, "fetch_image", lambda source, *, original: pytest.fail("Paused platforms cannot fetch"), raising=False)
    run = runtime(adapters={"x": FakeAdapter(), "telegram": telegram})
    incoming = run.engine.sessions.incoming
    ref = incoming.register({**SOURCE, "author_id": "2000002"})
    until = NOW + timedelta(minutes=10)
    run.engine.backoff.apply(BackoffSignal("global_pause", until=until), "telegram", NOW)
    scope = Scope("dm", "telegram", "ct", "2000002")
    viewed = run.engine.sessions._core(ToolCall("view", "image_view", {"ref": ref}), scope, [], NOW)
    assert viewed.error and viewed.data == "Telegram is paused until " + until.astimezone(run.config.zone).isoformat()
    assert not run.engine.budget.current(NOW)["reservations"]
    incoming.items[ref].viewed = FetchedImage(PNG, "image/png", "photo")
    saved = run.engine.sessions._core(ToolCall("save", "sticker_save", {
        "ref": ref, "name": "wave", "shows": "A cat waves", "use_when": "Greeting"}), scope, [], NOW)
    assert not saved.error and run.engine.drawings.image(saved.data["id"]) == (PNG, "image/png")
