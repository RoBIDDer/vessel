"""Real Telegram adapter driven by Heartbeat and the deterministic fake model."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeAdapter, FakeMemory
from tests.fakes.telegram import OWNER, PERSON, PNG, TOKEN, adapter, message, ok, update
from tests.fakes.transport import FakeTransport, response
from tests.test_sessions import reply
from vessel.config import InstanceConfig
from vessel.core.history import recent_history
from vessel.core.session import Limits
from vessel.http import HttpResponse, TransportError
from vessel.types import BackoffSignal, ChatResult, Json, Scope, ToolCall


def records(run: SimpleNamespace) -> list[Json]:
    return [json.loads(line) for path in run.ledger.root.rglob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]


def starts(run: SimpleNamespace) -> list[str]:
    return [messages[1]["content"] for messages, _, _ in run.provider.calls if len(messages) == 2]


def test_collection_listing_open_reply_archive_and_private_scope(
        runtime: RuntimeFactory, tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([ok([update(1, person=OWNER), update(2)]), ok([]),
        ok([]), ok([]), ok([]), ok({"message_id": 100}), ok({"message_id": 101})])
    platform = adapter(tmp_path / "runtime", transport)
    selected = replace(config, owner={"telegram": OWNER})
    backend = FakeMemory({"private/monthly/2026-12.md": "owner-private-marker"})
    run = runtime(settings=selected, adapters={"telegram": platform}, backend=backend, script=[
        reply("telegram_dm_open", conversation=OWNER, count=1),
        reply("telegram_dm_open", conversation=PERSON, count=1, note="remember the exhibition"), ChatResult(),
        reply("telegram_dm_reply", text="owner answer"), ChatResult(),
        reply("telegram_dm_reply", text="person answer", recipient_id=OWNER, conversation_id=OWNER), ChatResult()])
    assert platform.owner_id == OWNER and platform.dry_run is False
    run.engine.collect(NOW)
    assert len(transport.calls) == 2 and not run.provider.calls and not records(run)
    assert "private-body" not in run.store.path.read_text(encoding="utf-8")
    original_ack = platform.acknowledge_events

    def checked_ack(events: tuple) -> None:
        archived = records(run)
        assert all(any(row["direction"] == "in" and row["payload"]["event_id"] == event.event_id for row in archived)
                   for event in events)
        assert all(json.dumps([event.platform, event.event_id], separators=(",", ":")) in run.store.data["seen"] for event in events)
        original_ack(events)

    monkeypatch.setattr(platform, "acknowledge_events", checked_ack)
    result = run.engine.run(NOW)
    assert result.sessions == 3 and result.sent == 2
    prompts = starts(run)
    assert "private-body" not in prompts[0] and "2 unread" not in prompts[0] and "1 unread" in prompts[0]
    assert prompts[0].index(OWNER) < prompts[0].index(PERSON)
    assert "private-body-1" in prompts[1] and "owner-private-marker" in prompts[1]
    assert "private-body-2" in prompts[2] and "owner-private-marker" not in prompts[2]
    assert "remember the exhibition" in prompts[2]
    main_messages = [messages for messages, _, _ in run.provider.calls if "Session: main\n" in messages[1]["content"]]
    assert "private-body" not in json.dumps(main_messages)
    assert platform.private_listing() == [] and not run.store.data["pending"]
    assert transport.body(6)["chat_id"] == PERSON
    assert (run.ledger.root / f"users/telegram-{PERSON}/2026-12-04.jsonl").exists()
    assert (run.ledger.root / f"users/telegram-{OWNER}/2026-12-04.jsonl").exists()
    assert all("private-body" not in text for path, text in backend.writes if path.startswith("public/"))


def test_proactive_open_uses_contact_without_new_messages(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([ok([]), ok([]), ok({"message_id": 100})])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[reply("telegram_dm_contacts"),
        reply("telegram_dm_open", conversation=PERSON, note="tell them about the exhibition"), ChatResult(),
        reply("telegram_dm_reply", text="hello again"), ChatResult()])
    run.store.data["adapter_data"]["telegram"] = {"contacts": {PERSON: {"name": "Example Person",
        "last_in": (NOW - timedelta(days=1)).isoformat(), "last_out": None}}}
    result = run.engine.run(NOW)
    assert result.sessions == 2 and result.sent == 1 and len(transport.calls) == 3
    assert "none (you opened this conversation yourself)" in starts(run)[1]
    assert "tell them about the exhibition" in starts(run)[1]
    assert not platform.private_listing()


@pytest.mark.parametrize("paused", ["x", "telegram"])
def test_two_platforms_keep_working_independently(runtime: RuntimeFactory, tmp_path: Path, paused: str) -> None:
    transport = FakeTransport([] if paused == "telegram" else [ok([update()]), ok([]), ok([]), ok({"message_id": 100})])
    platform = adapter(tmp_path / "runtime", transport)
    x = FakeAdapter()
    script = ([reply("x_post", text="public message"), ChatResult()] if paused == "telegram" else
              [reply("telegram_dm_open", conversation=PERSON), ChatResult(), reply("telegram_dm_reply", text="hello"), ChatResult()])
    run = runtime(adapters={"x": x, "telegram": platform}, script=script)
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), paused, NOW)
    limits = run.engine.run(NOW)
    assert limits.sent == 1 and not run.engine.backoff.paused(NOW)
    if paused == "telegram":
        assert not transport.calls and x.polled and x.executed
    else:
        assert not x.polled and len(transport.calls) == 4


@pytest.mark.parametrize("images", [False, True])
@pytest.mark.parametrize("failure_kind", ["transport", "server", "invalid"])
def test_uncertain_send_is_final_cached_and_never_blocks_conversation(
        runtime: RuntimeFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture, images: bool, failure_kind: str) -> None:
    caplog.set_level(logging.INFO)
    leaked = f"failed {TOKEN} https://api.telegram.org/bot{TOKEN}/sendPhoto"
    failure = (TransportError(leaked) if failure_kind == "transport" else
        response({"ok": False, "description": leaked}, 503) if failure_kind == "server" else HttpResponse(200, {}, leaked.encode()))
    transport = FakeTransport([failure])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform})
    scope = Scope("dm", "telegram", PERSON, PERSON)
    run.store.data["session_rounds"][scope.key] = "fictional-round"
    args: Json = {"text": "hello"}
    if images:
        drawing = run.engine.drawings.add(PNG, "image/png", {})
        args["images"] = [drawing["id"]]
    call = ToolCall("send", "telegram_dm_reply", args)
    spec = next(tool for tool in platform.conversation_tools() if tool.writes)
    limits = Limits()
    first = run.engine.sessions._platform(call, scope, platform, spec, [], NOW, limits)
    assert first.error and first.data["error"] == "result_unknown"
    assert first.data["action_taken"] == "Telegram cannot confirm whether this was sent; it may have arrived"
    assert not limits.blocked and not run.engine.sessions.blocked_scope(scope)
    assert not run.store.data["attempts"] and not run.engine.budget.current(NOW)["reservations"]
    assert run.store.data["completed_actions"] and run.store.data["backoff"]["platforms"]["telegram"]["unknown"] == [NOW.isoformat()]
    second = run.engine.sessions._platform(call, scope, platform, spec, [], NOW, Limits())
    assert second.data == first.data and len(transport.calls) == 1
    row = records(run)[0]
    assert row["payload"]["delivered"] is None and row["payload"]["error"] is True
    history = recent_history(run.ledger, run.memory, scope, [], NOW, run.config)
    assert "may or may not have been sent" in "\n".join(history)
    combined = json.dumps(run.store.data) + json.dumps(records(run)) + caplog.text + json.dumps(first.data)
    assert TOKEN not in combined and "https://api.telegram.org" not in combined


@pytest.mark.parametrize("status", ["attempting", "pending_reconciliation"])
def test_crash_recovery_finishes_immediately_without_reservation_or_reconcile(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    transport = FakeTransport([])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform})
    scope = Scope("dm", "telegram", PERSON, PERSON)
    call = ToolCall("send", "telegram_dm_reply", {"text": "hello", "conversation_id": PERSON, "recipient_id": PERSON})
    token = run.engine.budget.reserve(call.name, 0, NOW)
    key = run.engine.sessions._fingerprint(call, scope)
    run.store.data["session_rounds"][scope.key] = "fictional-round"
    run.store.data["attempts"]["fictional-attempt"] = {"status": status, "platform": "telegram", "scope": scope.key,
        "bucket": f"users/telegram-{PERSON}", "reservation": token, "events": [], "round": "fictional-round", "action_key": key,
        "record": {"id": "fictional-attempt", "platform": "telegram", "direction": "out", "ts": NOW.isoformat(),
                   "payload": {"call": asdict(call)}}}
    run.store.save()
    restarted = runtime(adapters={"telegram": platform}, data_dir=run.data_dir)
    restarted.store.data["backoff"] = {"platforms": {"telegram": {"until": (NOW + timedelta(hours=1)).isoformat()}}}
    monkeypatch.setattr(platform, "reconcile", lambda *args: pytest.fail("Telegram cannot reconcile"))
    monkeypatch.setattr(restarted.engine.budget, "reserve", lambda *args: pytest.fail("Recovery must not reserve"))
    restarted.engine.sessions.recover(NOW + timedelta(seconds=1))
    assert not restarted.store.data["attempts"] and not restarted.engine.sessions.blocked_scope(scope)
    assert not restarted.engine.budget.current(NOW)["reservations"] and not transport.calls
    assert restarted.store.data["completed_actions"][key]["result"]["error"] == "result_unknown"
    assert records(restarted)[0]["payload"]["delivered"] is None


def test_heartbeat_continues_private_session_after_uncertain_send(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([ok([update()]), ok([]), ok([]), TransportError(TOKEN)])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[reply("telegram_dm_open", conversation=PERSON), ChatResult(),
        reply("telegram_dm_reply", text="hello"), reply("telegram_dm_reply", text="hello"), ChatResult()])
    limits = run.engine.run(NOW)
    assert limits.sessions == 2 and not limits.blocked and not run.store.data["pending"]
    assert not run.store.data["attempts"] and len(transport.calls) == 4
    assert "result_unknown" in json.dumps(run.provider.calls[-1][0])


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_read_more_bodies_stay_in_private_session_and_are_archived(
        runtime: RuntimeFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture, fetch_fails: bool) -> None:
    caplog.set_level(logging.INFO)
    transport = FakeTransport([ok([update(1), update(2)]), ok([]), ok([]),
                               TransportError(TOKEN) if fetch_fails else ok([])])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[reply("telegram_dm_open", conversation=PERSON, count=1), ChatResult(),
        reply("telegram_dm_read_more", count=1), ChatResult()])
    run.engine.run(NOW)
    main = [messages for messages, _, _ in run.provider.calls if "Session: main\n" in messages[1]["content"]]
    assert "private-body" not in json.dumps(main)
    private = run.provider.calls[-1][0]
    assert "private-body-2" in private[1]["content"]
    assert "private-body-1" in next(item["content"] for item in private if item.get("name") == "telegram_dm_read_more")
    assert len([row for row in records(run) if row["direction"] == "in"]) == 2
    assert not platform.private_listing()
    assert not run.store.data["backoff"].get("platforms", {}).get("telegram", {}).get("unknown")
    assert not run.engine.backoff.platform_paused("telegram", NOW)
    assert len(transport.calls) == 4 and TOKEN not in caplog.text
    assert ("action=telegram_read_more_fetch_failed" in caplog.text) == fetch_fails


def test_failed_archive_does_not_remove_opened_messages(runtime: RuntimeFactory, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([ok([update()]), ok([]), ok([])])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform})
    platform._fetch()
    run.store.data["session_rounds"]["main"] = "fictional-round"

    def fail(*args: object) -> None:
        raise OSError("archive unavailable")

    monkeypatch.setattr(run.ledger, "append", fail)
    with pytest.raises(OSError):
        run.engine.sessions._platform(ToolCall("open", "telegram_dm_open", {"conversation": PERSON}), Scope("main"), platform,
            platform.public_tools()[0], [], NOW, Limits())
    restarted = adapter(tmp_path / "runtime", FakeTransport([]))
    assert restarted.private_listing()[0]["unread_count"] == 1


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 429, 500])
def test_send_failures_never_leak_token_in_state_ledger_logs_or_model_results(
        runtime: RuntimeFactory, tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int) -> None:
    caplog.set_level(logging.INFO)
    transport = FakeTransport([response({"ok": False, "error_code": status,
        "description": TOKEN + f" https://api.telegram.org/bot{TOKEN}/sendMessage"}, status)])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"x": FakeAdapter(), "telegram": platform})
    scope = Scope("dm", "telegram", PERSON, PERSON)
    run.store.data["session_rounds"][scope.key] = "fictional-round"
    result = run.engine.sessions._platform(ToolCall("send", "telegram_dm_reply", {"text": "hello"}), scope, platform,
        next(tool for tool in platform.conversation_tools() if tool.writes), [], NOW, Limits())
    assert result.error
    combined = caplog.text + json.dumps(result.data)
    combined += "".join(path.read_text(encoding="utf-8") for path in run.data_dir.rglob("*")
                        if path.is_file() and path.suffix in {".json", ".jsonl"})
    assert TOKEN not in combined and "https://api.telegram.org" not in combined


def test_real_telegram_image_can_be_viewed_and_collected_with_no_url_saved(runtime: RuntimeFactory, tmp_path: Path) -> None:
    item = message(photo=[{"file_id": "fictional-photo", "width": 2, "height": 3}])
    transport = FakeTransport([ok([update(item=item)]), ok([]), ok([]),
        ok({"file_path": "photos/fictional.png"}), HttpResponse(200, {}, PNG)])
    platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[reply("telegram_dm_open", conversation=PERSON), ChatResult(),
        reply("image_view", ref="x1"), reply("sticker_save", ref="x1", name="wave",
            shows="An example wave", use_when="Greeting someone"), ChatResult()])
    run.engine.run(NOW)
    saved = run.engine.drawings.resolve("wave")
    assert run.engine.drawings.image(saved["id"]) == (PNG, "image/png")
    assert saved["source"] == {"kind": "telegram_photo", "author_id": PERSON, "date": "2026-12-04"}
    assert TOKEN not in json.dumps(saved) and len(transport.calls) == 5
