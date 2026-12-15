"""Durability, bounded retention and body-free conversation discovery."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.telegram import OWNER, PERSON, TOKEN, adapter, message, ok, settings, update
from tests.fakes.transport import FakeTransport
from vessel.adapters import build_adapter
from vessel.adapters.telegram import TelegramAdapter, TelegramError, inbox
from vessel.config import ConfigError, adapter_config
from vessel.http import HttpResponse, TransportError
from vessel.types import Json, Scope, ToolCall


def test_configuration_defaults_factory_and_environment_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert settings() == {"kind": "telegram", "token_env": "EXAMPLE_TELEGRAM_TOKEN", "enabled": True,
                          "collect_minutes": 10, "watch_minutes": 1.0}
    assert settings(collect_minutes=720)["collect_minutes"] == 720
    assert settings(watch_minutes=720)["watch_minutes"] == 720
    monkeypatch.delenv("EXAMPLE_TELEGRAM_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="EXAMPLE_TELEGRAM_TOKEN"):
        build_adapter("telegram", settings(), tmp_path, FakeTransport([]))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    platform = build_adapter("telegram", settings(), tmp_path, FakeTransport([]))
    assert isinstance(platform, TelegramAdapter)
    assert platform.watch_minutes == 1
    custom = build_adapter("telegram", settings(watch_minutes=0.5), tmp_path, FakeTransport([]))
    assert isinstance(custom, TelegramAdapter) and custom.watch_minutes == 0.5 and custom.collect_minutes == 10
    assert platform.name == "telegram" and platform.label == "Telegram" and not platform.can_reconcile
    assert not tmp_path.joinpath("telegram_inbox.json").exists()
    assert platform.price(ToolCall("price", "anything")) == 0
    with pytest.raises(ConfigError, match="name"):
        build_adapter("other", settings(), tmp_path)


@pytest.mark.parametrize("change", [{"collect_minutes": 0}, {"collect_minutes": -1}, {"collect_minutes": 721},
    {"collect_minutes": True}, {"collect_minutes": "10"}, {"collect_minutes": float("nan")},
    {"collect_minutes": float("inf")}, {"enabled": "yes"}, {"token_env": "inline:token"}, {"token": "forbidden"},
    {"watch_minutes": 0}, {"watch_minutes": -1}, {"watch_minutes": 720.1}, {"watch_minutes": True},
    {"watch_minutes": "1"}, {"watch_minutes": float("nan")}, {"watch_minutes": float("inf")}])
def test_invalid_configuration(change: dict) -> None:
    with pytest.raises(ConfigError):
        settings(**change)


def test_configuration_requires_token_variable_and_fixed_name() -> None:
    with pytest.raises(ConfigError):
        adapter_config("telegram", {"kind": "telegram"})
    with pytest.raises(ConfigError):
        adapter_config("other", {"kind": "telegram", "token_env": "EXAMPLE_TELEGRAM_TOKEN"})


def test_pages_are_saved_before_offset_confirmation_and_restarted_without_loss(tmp_path: Path) -> None:
    class CheckedTransport(FakeTransport):
        def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpResponse:
            if self.calls:
                assert body is not None
                expected = json.loads(body)["offset"]
                persisted = json.loads((tmp_path / "telegram_inbox.json").read_text(encoding="utf-8"))
                assert persisted["offset"] == expected
                assert sum(len(value["messages"]) for value in persisted["conversations"].values()) == len(self.calls)
            return super().request(method, url, headers, body, timeout)

    transport = CheckedTransport([ok([update(1)]), ok([update(2)]), ok([])])
    platform = adapter(tmp_path, transport)
    platform.collect(NOW)
    assert [transport.body(i)["offset"] for i in range(3)] == [0, 2, 3]
    assert all(transport.body(i)["timeout"] == 0 and transport.body(i)["limit"] == 100
               and transport.body(i)["allowed_updates"] == ["message"] for i in range(3))
    assert json.loads(platform.path.read_text(encoding="utf-8"))["offset"] == 0
    if os.name != "nt":
        assert platform.path.stat().st_mode & 0o777 == 0o600
    restarted_transport = FakeTransport([ok([update(2), update(3)]), ok([])])
    restarted = adapter(tmp_path, restarted_transport)
    restarted.collect(NOW)
    assert restarted_transport.body(0)["offset"] == 0
    assert restarted.private_listing()[0]["unread_count"] == 3
    # Contact metadata can be rebuilt even if state.json was not saved before the crash.
    assert PERSON in restarted.data["contacts"]
    assert "private-body" not in json.dumps(restarted.data)


def test_empty_pages_reset_offset_once_and_next_fetch_accepts_lower_ids(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([ok([update(100)]), ok([]), ok([]),
                               ok([update(1, item=message(101))]), ok([])])
    platform = adapter(tmp_path, transport)
    writes: list[int] = []
    write_json = inbox.write_json

    def record_write(path: Path, value: Json) -> None:
        write_json(path, value)
        writes.append(value["offset"])

    monkeypatch.setattr(inbox, "write_json", record_write)
    platform.collect(NOW)
    assert writes == [101, 0]
    assert platform.mailbox["offset"] == json.loads(platform.path.read_text(encoding="utf-8"))["offset"] == 0
    platform.collect(NOW)
    assert writes == [101, 0]  # Empty responses at offset zero do not rewrite the inbox.
    platform.collect(NOW)
    assert [transport.body(i)["offset"] for i in range(5)] == [0, 101, 0, 0, 2]
    assert writes == [101, 0, 2, 0]
    assert [item["event_id"] for item in platform.mailbox["conversations"][PERSON]["messages"]] == [
        f"{PERSON}:100", f"{PERSON}:101"]


@pytest.mark.parametrize("previous_offset", [101, 500])
def test_page_uses_its_own_maximum_id_even_when_offset_stays_equal_or_decreases(
        tmp_path: Path, previous_offset: int) -> None:
    inbox.save(tmp_path / "telegram_inbox.json", {"offset": previous_offset, "conversations": {}}, dry_run=False)
    transport = FakeTransport([ok([update(3, item=message(102)), update(100, item=message(101)),
                                   update(2, item=message(103))]), ok([])])
    platform = adapter(tmp_path, transport)
    platform.collect(NOW)
    assert [transport.body(i)["offset"] for i in range(2)] == [previous_offset, 101]
    assert platform.mailbox["offset"] == 0
    assert [item["event_id"] for item in platform.mailbox["conversations"][PERSON]["messages"]] == [
        f"{PERSON}:{i}" for i in (101, 102, 103)]


@pytest.mark.parametrize("failure", ["confirmation", "reset"])
def test_restart_before_offset_reset_preserves_the_saved_page(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    transport = FakeTransport([ok([update(100)]), TransportError(TOKEN) if failure == "confirmation" else ok([])])
    platform = adapter(tmp_path, transport)
    write_json = inbox.write_json

    def fail_reset(path: Path, value: Json) -> None:
        if value["offset"] == 0:
            raise OSError("disk full")
        write_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "write_json", fail_reset)
        with pytest.raises(TelegramError if failure == "confirmation" else OSError):
            platform.collect(NOW)
    assert len(transport.calls) == 2
    assert platform.mailbox["offset"] == json.loads(platform.path.read_text(encoding="utf-8"))["offset"] == 101
    restarted_transport = FakeTransport([ok([update(100), update(101)]), ok([])])
    restarted = adapter(tmp_path, restarted_transport)
    restarted.collect(NOW)
    assert [restarted_transport.body(i)["offset"] for i in range(2)] == [101, 102]
    assert restarted.mailbox["offset"] == 0
    assert [item["event_id"] for item in restarted.mailbox["conversations"][PERSON]["messages"]] == [
        f"{PERSON}:100", f"{PERSON}:101"]


def test_page_without_valid_update_ids_keeps_offset_and_inbox(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = {"offset": 101, "conversations": {}}
    inbox.save(tmp_path / "telegram_inbox.json", saved, dry_run=False)
    transport = FakeTransport([ok([None, {}, {"update_id": "1"}, {"update_id": True}, {"update_id": -1}])])
    platform = adapter(tmp_path, transport)
    monkeypatch.setattr(inbox, "write_json", lambda *args: pytest.fail("A page without IDs must not be saved"))
    platform.collect(NOW)
    assert len(transport.calls) == 1 and platform.mailbox == saved
    assert json.loads(platform.path.read_text(encoding="utf-8")) == saved


def test_failed_atomic_write_never_acknowledges_or_updates_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([ok([update()])])
    platform = adapter(tmp_path, transport)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(inbox, "write_json", fail)
    with pytest.raises(OSError):
        platform.collect(NOW)
    assert len(transport.calls) == 1 and platform.mailbox["offset"] == 0
    assert not platform.mailbox["conversations"] and not platform.path.exists()
    assert not platform.data["contacts"]


def test_fetch_page_cap_dedup_bad_messages_and_ignored_chat_types(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    invalid = message(3)
    invalid["date"] = "bad date private-content-marker"
    page = [update(1), update(2, item=message(1)), update(3, item=invalid)]
    for index, chat_type in enumerate(("group", "supergroup", "channel"), 4):
        page.append(update(index, item=message(index, chat={"id": -123, "type": chat_type})))
    page.extend([update(7, item=message(7, **{"from": {"id": 2000003, "is_bot": True}})),
                 {"update_id": 8, "channel_post": message(8)}, {"update_id": 9, "message": "malformed"}])
    transport = FakeTransport([ok(page), *[ok([update(i)]) for i in range(10, 29)]])
    platform = adapter(tmp_path, transport)
    platform._fetch()
    assert len(transport.calls) == 20 and platform.mailbox["offset"] == 29
    assert json.loads(platform.path.read_text(encoding="utf-8"))["offset"] == 29
    assert platform.private_listing()[0]["unread_count"] == 20
    assert caplog.text.count("action=telegram_message_skipped") == 2
    assert "private-content-marker" not in caplog.text and TOKEN not in caplog.text
    assert set(platform.data["contacts"]) == {PERSON}


@pytest.mark.parametrize("content", ["broken {", "[]", '{"offset":true,"conversations":{}}',
    '{"offset":1,"conversations":{"2000002":{"messages":[{}]}}}'])
def test_invalid_inbox_is_preserved_and_collection_restarts(tmp_path: Path, caplog: pytest.LogCaptureFixture, content: str) -> None:
    caplog.set_level(logging.INFO)
    path = tmp_path / "telegram_inbox.json"
    path.write_text(content, encoding="utf-8")
    platform = adapter(tmp_path, FakeTransport([ok([update()]), ok([])]))
    platform._fetch()
    saved = list(tmp_path.glob("telegram_inbox.bad-*.json"))
    assert len(saved) == 1 and saved[0].read_text(encoding="utf-8") == content
    assert platform.mailbox["offset"] == 0 and platform.private_listing()[0]["unread_count"] == 1
    assert "action=telegram_inbox_invalid" in caplog.text


def test_retention_per_person_total_owner_priority_and_dropped_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(inbox, "MAX_PER_CONVERSATION", 3)
    monkeypatch.setattr(inbox, "MAX_MESSAGES", 4)
    transport = FakeTransport([ok([*[update(i, person=OWNER) for i in range(1, 5)],
                                  *[update(i) for i in range(5, 9)]]), ok([]), ok([])])
    platform = adapter(tmp_path, transport)
    platform.owner_id = OWNER
    platform._fetch()
    owner, person = (platform.mailbox["conversations"][identity] for identity in (OWNER, PERSON))
    assert [item["event_id"] for item in owner["messages"]] == [f"{OWNER}:{i}" for i in (2, 3, 4)]
    assert len(person["messages"]) == 1 and person["dropped"] == 3 and owner["dropped"] == 1
    result = platform.execute(ToolCall("open", "telegram_dm_open", {"conversation": PERSON}), Scope("main"))
    assert result.data["dropped"] == 3 and platform.mailbox["conversations"][PERSON]["dropped"] == 0
    assert sum(len(value["messages"]) for value in platform.mailbox["conversations"].values()) == 4


def test_actual_retention_constants_and_contact_cap_owner_exemption() -> None:
    assert (inbox.MAX_PER_CONVERSATION, inbox.MAX_MESSAGES, inbox.MAX_CONTACTS) == (200, 5000, 5000)
    contacts = {str(2000000 + i): {"name": "Example", "last_in": (NOW + timedelta(seconds=i)).isoformat(), "last_out": None}
                for i in range(5002)}
    contacts[OWNER]["last_in"] = (NOW - timedelta(days=1)).isoformat()
    inbox.trim_contacts(contacts, OWNER)
    assert len(contacts) == 5000 and OWNER in contacts and "2000000" not in contacts and "2000002" not in contacts


def test_dry_run_never_requests_writes_or_quarantines_inbox(tmp_path: Path, runtime: RuntimeFactory) -> None:
    directory = tmp_path / "runtime"
    directory.mkdir()
    path = directory / "telegram_inbox.json"
    path.write_text("corrupt", encoding="utf-8")
    transport = FakeTransport([])
    platform = adapter(directory, transport)
    run = runtime(adapters={"telegram": platform}, data_dir=directory, dry_run=True)
    assert platform.dry_run is True and platform.owner_id is None
    run.engine.collect(NOW)
    platform.poll({"data": {}})
    assert platform.private_listing() == []
    platform.acknowledge_events(())
    assert not transport.calls and path.read_text(encoding="utf-8") == "corrupt"
    assert not list(directory.glob("telegram_inbox.bad-*.json"))


def test_open_latest_events_read_more_acknowledgement_and_restart(tmp_path: Path) -> None:
    transport = FakeTransport([ok([update(i) for i in range(1, 5)]), ok([]), ok([]), ok([])])
    platform = adapter(tmp_path, transport)
    platform._fetch()
    assert "earlier_unread" not in platform.private_listing()[0]
    result = platform.execute(ToolCall("open", "telegram_dm_open", {"conversation": PERSON, "count": 2, "note": "follow up"}), Scope("main"))
    assert result.data == {"read": 2, "earlier_unread": 2, "message": "This conversation will be processed after this session ends"}
    assert [event.event_id for event in result.events] == [f"{PERSON}:3", f"{PERSON}:4"]
    assert result.opened[0].note == "follow up" and "private-body" not in json.dumps(result.data)
    assert platform.private_listing()[0]["unread_count"] == 4
    restarted = adapter(tmp_path, FakeTransport([ok([])]))
    assert restarted.private_listing()[0]["unread_count"] == 4  # Crash before core acknowledgement loses nothing.
    restarted.acknowledge_events(result.events)
    assert restarted.private_listing()[0]["unread_count"] == 2 and restarted.private_listing()[0]["earlier_unread"] is True
    more = restarted.execute(ToolCall("more", "telegram_dm_read_more", {"count": 1}), Scope("dm", "telegram", PERSON, PERSON))
    assert more.events[0].event_id == f"{PERSON}:2" and more.data["earlier_unread"] == 1
    restarted.acknowledge_events(more.events)
    assert restarted.private_listing()[0]["unread_count"] == 1


@pytest.mark.parametrize("retention", ["dropped", "trimmed"])
def test_new_messages_reset_opened_after_retained_conversation_becomes_empty(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retention: str) -> None:
    transport = FakeTransport([ok([update(1), update(2)]), ok([]), ok([]), ok([update(3, person=OWNER)]), ok([])])
    platform = adapter(tmp_path, transport)
    platform.owner_id = OWNER
    platform.collect(NOW)
    opened = platform.execute(ToolCall("open", "telegram_dm_open", {"conversation": PERSON, "count": 1}), Scope("main"))
    if retention == "dropped":
        monkeypatch.setattr(inbox, "MAX_PER_CONVERSATION", 1)
    else:
        monkeypatch.setattr(inbox, "MAX_MESSAGES", 1)
    platform.collect(NOW)
    platform.acknowledge_events(opened.events)
    conversation = platform.mailbox["conversations"][PERSON]
    assert not conversation["messages"] and conversation["opened"] and conversation["dropped"] > 0
    monkeypatch.setattr(inbox, "MAX_MESSAGES", 5000)
    restarted = adapter(tmp_path, FakeTransport([ok([update(4)]), ok([])]))
    restarted.owner_id = OWNER
    restarted.collect(NOW)
    listing = next(item for item in restarted.private_listing() if item["conversation"] == PERSON)
    assert listing["unread_count"] == 1 and "earlier_unread" not in listing
    saved = json.loads(restarted.path.read_text(encoding="utf-8"))["conversations"][PERSON]
    assert saved["opened"] is False and saved["dropped"] == conversation["dropped"]


def test_empty_open_known_contacts_unknown_rejected_fetch_failure_and_order(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = FakeTransport([TransportError(TOKEN)])
    platform = adapter(tmp_path, transport)
    platform.owner_id = OWNER
    platform.data["contacts"] = {str(2000000 + i): {"name": f"Example {i}", "last_in": NOW.isoformat(),
        "last_out": (NOW + timedelta(seconds=i)).isoformat()} for i in range(1, 61)}
    unknown = platform.execute(ToolCall("open", "telegram_dm_open", {"conversation": "9999999"}), Scope("main"))
    assert unknown.error and not transport.calls
    known = platform.execute(ToolCall("open", "telegram_dm_open", {"conversation": PERSON}), Scope("main"))
    assert not known.error and known.events == () and known.opened[0].user_id == PERSON
    contacts = platform.execute(ToolCall("contacts", "telegram_dm_contacts"), Scope("main")).data
    assert contacts["total"] == 60 and len(contacts["contacts"]) == 50
    assert contacts["contacts"][0]["owner"] is True and contacts["contacts"][0]["conversation"] == OWNER
    assert contacts["contacts"][1]["conversation"] == "2000060"
    assert all("owner" not in contact for contact in contacts["contacts"][1:])
    assert "private-body" not in json.dumps(contacts) and TOKEN not in caplog.text


@pytest.mark.parametrize("name,args", [("telegram_dm_open", {"conversation": PERSON, "count": 0}),
    ("telegram_dm_open", {"conversation": PERSON, "note": "x" * 501}),
    ("telegram_dm_read_more", {"count": True}), ("telegram_dm_read_more", {})])
def test_open_parameter_validation(tmp_path: Path, name: str, args: dict) -> None:
    assert adapter(tmp_path, FakeTransport([])).validate(ToolCall("bad", name, args))


def test_read_more_and_reply_cannot_change_recipient(tmp_path: Path) -> None:
    transport = FakeTransport([])
    platform = adapter(tmp_path, transport)
    scope = Scope("dm", "telegram", PERSON, PERSON)
    for tool in ("telegram_dm_read_more", "telegram_dm_reply"):
        result = platform.execute(ToolCall("wrong", tool, {"count": 1, "text": "hello", "recipient_id": OWNER}), scope)
        assert result.error
    assert not transport.calls
