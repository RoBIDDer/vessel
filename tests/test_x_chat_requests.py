"""Offline message request pagination, decryption, acceptance and heartbeat flows."""

from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.transport import response
from tests.test_m10_flow import ledger_records
from tests.test_m10_private import open_call, page
from tests.test_sessions import reply, sessions
from tests.test_x_chat import (
    API_CONVERSATION, CONVERSATION, SCOPE, conversation, conversations, message,
    message_request, platform, poll, public, query, send,
)
import vessel.adapters.x.chat_crypto as crypto_module
from vessel.adapters.x.chat_crypto import ChatCryptoError, DecryptResult, XdkChatCrypto
from vessel.adapters.x.errors import XError
from vessel.core.state import StateStore
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, Json, Scope


def request_page(*items: object, **meta: object) -> HttpResponse:
    return response({"data": list(items), "meta": meta})


def plain(identity: str = "3000001", **changes: object) -> Json:
    return message(identity, verified=False, conversation_key_version=None, plain=True, **changes)


def test_load_explicitly_enables_strict_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []

    class Chat:
        def import_keys(self, params: object) -> None:
            calls.append(("keys", params))

        def set_identity(self, params: object) -> None:
            calls.append(("identity", params))

        def set_cache_keys(self, value: bool) -> None:
            calls.append(("cache", value))

        def set_reject_unverified(self, value: bool) -> None:
            calls.append(("strict", value))

    sdk = SimpleNamespace(Chat=Chat, ChatXdkError=RuntimeError,
                          ImportKeysParams=lambda keys, **kwargs: (keys, kwargs),
                          SetIdentityParams=lambda *args: args)
    monkeypatch.setattr(crypto_module, "_sdk", lambda: sdk)
    XdkChatCrypto().load(base64.b64encode(b"fictional-keys").decode("ascii"), "1", "1000002")
    assert calls == [("keys", (b"fictional-keys", {"signing_key_version": "1"})),
                     ("identity", ("1000002", "1")), ("cache", True), ("strict", True)]


@pytest.mark.parametrize("verified,version,expected_plain", [
    (False, None, True), (False, "1", False), (False, "", False), (None, None, False), (True, "1", False),
])
@pytest.mark.parametrize("field", [None, "errors", "unverified_key_changes", "undecryptable_key_changes",
                                   "rejected_signing_keys", "missing_signing_keys"])
def test_plain_normalization_preserves_sdk_errors_and_strips_images(monkeypatch: pytest.MonkeyPatch,
                                                                  verified: bool | None, version: str | None,
                                                                  expected_plain: bool, field: str | None) -> None:
    sdk = SimpleNamespace(ChatXdkError=RuntimeError, DecryptEventsParams=lambda events: events)
    monkeypatch.setattr(crypto_module, "_sdk", lambda: sdk)
    event = {"type": "Message", "id": "fictional-uuid", "sequence_id": "3000001", "sender_id": "1000003",
             "conversation_id": CONVERSATION, "created_at_msec": int(NOW.timestamp() * 1000),
             "verified": verified, "conversation_key_version": version,
             "content": {"text": "private-plain-marker", "attachments": [{"media": {
                 "type": "IMAGE", "media_hash_key": "fictional-hash", "dimensions": {"width": 1, "height": 1}}}]}}
    raw = {"events": [{"original_b64": "encoded", "event": event}]}
    if field:
        raw[field] = {"0": "private-sdk-error"}
    crypto = XdkChatCrypto()
    crypto.chat = SimpleNamespace(decrypt_events=lambda events: raw)
    decoded = crypto.decrypt(["encoded"]).items[0]
    assert decoded["message"].get("plain", False) is expected_plain
    assert bool(decoded["message"]["images"]) is not expected_plain
    assert bool(decoded["error"]) is (field is not None or (verified is not True and not expected_plain))


@pytest.mark.parametrize("timestamp_fields,expected", [
    ({}, None), ({"created_at_msec": None}, None), ({"created_at_msec": "not-a-number"}, None),
    ({"created_at_msec": []}, None), ({"created_at_msec": {}}, None),
    ({"created_at_msec": float("nan")}, None), ({"created_at_msec": float("inf")}, None),
    ({"created_at_msec": 10 ** 100}, None),
    ({"created_at_msec": int(NOW.timestamp() * 1000)}, NOW.isoformat()),
    ({"created_at_msec": str(int(NOW.timestamp() * 1000))}, NOW.isoformat()),
])
def test_sdk_normalization_tolerates_missing_or_invalid_timestamps_in_a_batch(monkeypatch: pytest.MonkeyPatch,
                                                                           timestamp_fields: Json,
                                                                           expected: str | None) -> None:
    sdk = SimpleNamespace(ChatXdkError=RuntimeError, DecryptEventsParams=lambda events: events)
    monkeypatch.setattr(crypto_module, "_sdk", lambda: sdk)
    event = {"type": "Message", "id": "3000001", "sequence_id": "3000001", "sender_id": "1000003",
             "conversation_id": CONVERSATION, "verified": True, "conversation_key_version": "1",
             "content": {"text": "offline hello", "attachments": []}}
    raw = {"events": [
        {"original_b64": "subject", "event": {**event, **timestamp_fields}},
        {"original_b64": "valid", "event": {**event, "id": "3000002", "sequence_id": "3000002",
                                             "created_at_msec": int(NOW.timestamp() * 1000)}},
    ]}
    crypto = XdkChatCrypto()
    crypto.chat = SimpleNamespace(decrypt_events=lambda events: raw)
    result = crypto.decrypt(["subject", "valid"])
    assert [item["error"] for item in result.items] == [None, None]
    assert [item["message"]["created_at"] for item in result.items] == [expected, NOW.isoformat()]
    assert [item["message"]["text"] for item in result.items] == ["offline hello", "offline hello"]


@pytest.mark.parametrize("message_time,item_time,expected", [
    ({"created_at": NOW.isoformat()}, {"created_at": (NOW - timedelta(hours=1)).isoformat()}, NOW),
    ({"created_at": NOW.isoformat()}, {}, NOW),
    ({}, {"created_at": NOW.isoformat()}, NOW),
    ({"created_at": None}, {"created_at": NOW.isoformat()}, NOW),
    ({}, {}, None), ({"created_at": None}, {}, None), ({"created_at": None}, {"created_at": None}, None),
])
def test_event_times_prefer_decoded_then_api_and_skip_only_untimed_message(tmp_path: Path,
                                                                        monkeypatch: pytest.MonkeyPatch,
                                                                        caplog: pytest.LogCaptureFixture,
                                                                        message_time: Json, item_time: Json,
                                                                        expected: datetime | None) -> None:
    caplog.set_level(logging.INFO)
    subject = message("3000002", text="private-untimed-marker")
    del subject["created_at"]
    subject.update(message_time)
    fake = FakeChatCrypto({"before": message(), "subject": subject, "after": message("3000003")})
    x, transport, _ = platform(tmp_path, monkeypatch, [], fake)
    events = x.chat.events(CONVERSATION, [
        {"id": "3000001", "encoded_event": "before"},
        {"id": "3000002", "encoded_event": "subject", **item_time},
        {"id": "3000003", "encoded_event": "after"},
    ], [])
    assert [item.event_id for item in events] == (["3000001", "3000003"] if expected is None else
                                                ["3000001", "3000002", "3000003"])
    assert [item.created_at for item in events] == ([NOW, NOW] if expected is None else [NOW, expected, NOW])
    marker = f"action=x_chat_message_skipped conversation={CONVERSATION}"
    assert caplog.text.count(marker) == int(expected is None)
    assert "private-untimed-marker" not in caplog.text and not transport.calls


@pytest.mark.parametrize("is_request", [False, True])
@pytest.mark.parametrize("decoded,error", [(message(verified=False, conversation_key_version="1"), None),
                                           (plain(), "errors"), (message(), "missing_signing_keys")])
def test_shared_event_renderer_keeps_unverified_and_sdk_errors_hidden(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch,
                                                                    is_request: bool, decoded: Json, error: str | None) -> None:
    x, _, fake = platform(tmp_path, monkeypatch, [])
    monkeypatch.setattr(fake, "decrypt", lambda events: DecryptResult([
        {"index": 0, "message": decoded, "error": error}], {}))
    x.chat.data["first_sync_start"] = (NOW - timedelta(days=1)).isoformat()
    events = x.chat.events(CONVERSATION, [{"id": "3000001", "encoded_event": "encoded"}], [],
                           SCOPE.user_id if is_request else None)
    assert [item.text for item in events] == [("[message request] " if is_request else "") + "[message could not be decrypted]"]
    assert events[0].raw["images"] == events[0].raw["media"] == []


def test_both_inboxes_use_real_format_prefixes_and_sequence_ids(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    other = "1000002:1000004"
    fake = FakeChatCrypto({"encoded-3000001": plain(id="fictional-message-uuid", text="private-priority-marker"),
                           "filtered": plain("3000002", sender_id="1000004", conversation_id=other,
                                             text="private-filtered-marker")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request(message_events=[None, "", {}, "encoded-3000001"],
                                     conversation_key_events=["", 1, {}, "priority-key"])),
        request_page(message_request(conversation_id=other.replace(":", "-"), sender_id="1000004",
                                     message_events=["filtered"], conversation_key_events=["filtered-key"]))], fake)
    result = poll(x)
    assert [item.text for item in result.events] == ["[message request] private-priority-marker",
        "[message request, filtered by X as low quality] private-filtered-marker"]
    assert [item.event_id for item in result.events] == ["3000001", "3000002"]
    assert [item.raw["request_inbox"] for item in result.events] == ["you_may_know", "low_quality"]
    assert all(item.raw["message_request"] is True and item.raw["request_id"] == item.author_id for item in result.events)
    assert [(query(transport, i)["inbox_type"], query(transport, i)["max_results"]) for i in (2, 3)] == [
        (["you_may_know"], ["50"]), (["low_quality"], ["50"])]
    assert ("decrypt", ["encoded-3000001", "priority-key"]) in fake.calls
    assert ("decrypt", ["filtered", "filtered-key"]) in fake.calls
    assert x.chat.data["requests"] == {CONVERSATION: "1000003", other: "1000004"}
    assert "private-priority-marker" not in caplog.text and "private-filtered-marker" not in caplog.text
    assert result.cost_usd == 0 and not transport.responses


def test_empty_pages_follow_next_token_ignoring_has_more_and_saved_request_token(tmp_path: Path,
                                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message()})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(next_token="priority-2", has_more=False), request_page(message_request()),
        request_page(next_token="filtered-2"), request_page(has_more=True)], fake)
    x.data = {"chat": {"sweep": {"at": NOW.isoformat(), "start": NOW.isoformat(), "queue": [],
                                "listed": False, "request_token": "obsolete-token"}}}
    snapshots: list[Json] = []
    x.media_checkpoint = lambda: snapshots.append(deepcopy(x.data))
    assert len(poll(x).events) == 1
    assert [query(transport, i).get("pagination_token") for i in range(2, 6)] == [
        None, ["priority-2"], None, ["filtered-2"]]
    assert all("sweep" not in snapshot["chat"] for snapshot in snapshots)
    assert not transport.responses


def test_request_pagination_stops_after_five_pages_per_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        *[request_page(next_token=f"page-{index}") for _ in range(2) for index in range(1, 6)]])
    assert poll(x).reached_cursor
    assert len(transport.calls) == 12 and not transport.responses
    for start, inbox in ((2, "you_may_know"), (7, "low_quality")):
        assert all(query(transport, i)["inbox_type"] == [inbox] for i in range(start, start + 5))
        assert "pagination_token" not in query(transport, start)
        assert query(transport, start + 4)["pagination_token"] == ["page-4"]


@pytest.mark.parametrize("failure", [request_page(next_token="same"), response({"detail": "private-error-marker"}, 503),
                                     response({"data": [], "errors": [{}]}), TransportError("private-error-marker")])
def test_inbox_failure_retains_prior_events_and_reads_other_inbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               caplog: pytest.LogCaptureFixture,
                                                               failure: HttpResponse | Exception) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000001": message(), "filtered": message("3000002", sender_id="1000004")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request(), next_token="same"), failure,
        request_page(message_request(conversation_id="1000002-1000004", sender_id="1000004", message_events=["filtered"]))], fake)
    result = poll(x)
    assert [item.event_id for item in result.events] == ["3000001", "3000002"] and result.reached_cursor
    assert caplog.text.count("action=x_chat_requests_failed") == 1 and "private-error-marker" not in caplog.text
    assert query(transport, 4)["inbox_type"] == ["low_quality"] and not transport.responses


@pytest.mark.parametrize("events", [None, [], "not-a-list", [None, "", {}]])
def test_fallback_create_event_and_legacy_markers_do_not_hide_messages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                   events: object) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message()})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request(message_events=events)), request_page()], fake)
    x.data = {"chat": {"request_markers": {"4000001": "old-marker"}, "accepted": ["4000001"]}}
    assert [item.event_id for item in poll(x).events] == ["3000001"]
    assert x.chat.data["requests"] == {CONVERSATION: "1000003"}
    assert "request_markers" in x.chat.data and x.chat.data["accepted"] == ["4000001"]


def test_invalid_records_do_not_block_valid_request_and_empty_request_is_remembered(tmp_path: Path,
                                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message()})
    bad = [None, "broken", 1, {}, message_request(conversation_id=""), message_request(conversation_id=None),
           message_request(sender_id=None), message_request(sender_id="abc"), message_request(sender_id="1000002"),
           message_request(sender_id="１２３"), message_request(sender_id=1000003)]
    empty = message_request(conversation_id="1000002-1000005", sender_id="1000005", message_events=[],
                            encoded_message_create_event=None)
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(*bad, empty, message_request()), request_page()], fake)
    assert [item.event_id for item in poll(x).events] == ["3000001"]
    assert x.chat.data["requests"] == {CONVERSATION: "1000003", "1000002:1000005": "1000005"}
    assert "1000002:1000005" not in x.chat.data["conversations"]
    assert [value for name, value in fake.calls if name == "decrypt"] == [["encoded-3000001"]]


def test_requests_sort_dedupe_filter_and_update_top_for_all_decoded_messages(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    first = NOW - timedelta(hours=24)
    fake = FakeChatCrypto({
        "encoded-3000001": message(id="fictional-uuid-1"),
        "encoded-3000002": message("3000002", id="fictional-uuid-2"),
        "own": message("3000004", sender_id="1000002"),
        "old": message("3000003", created_at=(first - timedelta(microseconds=1)).isoformat()),
        "new": message("3000005", id="fictional-uuid-5"),
    })
    original = message_request(message_events=["own", "encoded-3000002", "old", "encoded-3000001", "encoded-3000001"])
    updated = message_request(message_events=["new", *original["message_events"]])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        *[item for request in (original, original, updated) for item in
          (conversations(has_message_requests=True), request_page(request), request_page())]], fake)
    assert [item.event_id for item in poll(x).events] == ["3000001", "3000002"]
    assert x.chat.read_state(CONVERSATION)["top"] == "3000004"
    x.chat.data["requests"][CONVERSATION] = "obsolete-request-id"
    assert not poll(x).events
    assert x.chat.data["requests"][CONVERSATION] == "1000003"
    assert [item.event_id for item in poll(x).events] == ["3000005"]
    assert x.chat.read_state(CONVERSATION)["top"] == "3000005" and not transport.responses


@pytest.mark.parametrize("changes", [{"sender_id": "1000002"}, {"created_at": (NOW - timedelta(days=2)).isoformat()}])
def test_invisible_decoded_messages_still_advance_top(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changes: Json) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message(**changes)})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request()), request_page()], fake)
    assert not poll(x).events
    assert x.chat.read_state(CONVERSATION)["top"] == "3000001"


@pytest.mark.parametrize("timestamp_fields", [{}, {"created_at": None}])
def test_untimed_request_message_is_skipped_without_losing_other_messages(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch,
                                                                       caplog: pytest.LogCaptureFixture,
                                                                       timestamp_fields: Json) -> None:
    caplog.set_level(logging.INFO)
    untimed = message("3000002", text="private-untimed-request-marker")
    del untimed["created_at"]
    untimed.update(timestamp_fields)
    fake = FakeChatCrypto({"untimed": untimed, "encoded-3000001": message()})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request(message_events=["untimed", "encoded-3000001"])), request_page()], fake)
    assert [item.event_id for item in poll(x).events] == ["3000001"]
    assert x.chat.read_state(CONVERSATION)["top"] == "3000002"
    assert f"action=x_chat_request_skipped conversation={CONVERSATION}" in caplog.text
    assert "private-untimed-request-marker" not in caplog.text and not transport.responses


@pytest.mark.parametrize("saved", [None, "3000000"])
@pytest.mark.parametrize("broken", [None, ChatCryptoError("decryption"), message(sequence_id=None), message(sequence_id="bad")])
def test_undecryptable_requests_emit_nothing_and_leave_top_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                 caplog: pytest.LogCaptureFixture,
                                                                 saved: str | None, broken: object) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000001": broken})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request()), request_page()], fake)
    x.data = {"chat": {"conversations": {CONVERSATION: {"top": saved, "segments": []}}}}
    assert not poll(x).events and x.chat.read_state(CONVERSATION)["top"] == saved
    assert f"action=x_chat_request_undecryptable conversation={CONVERSATION}" in caplog.text
    assert x.chat.data["requests"] == {CONVERSATION: "1000003"}


@pytest.mark.parametrize("saved", [None, "3000000"])
@pytest.mark.parametrize("has_more", [False, True])
def test_earlier_messages_notice_only_on_first_visible_message_of_first_visit(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch,
                                                                           saved: str | None, has_more: bool) -> None:
    fake = FakeChatCrypto({"encoded-3000001": plain(), "encoded-3000002": plain("3000002"),
                           "own": message("3000003", sender_id="1000002")})
    request = message_request(message_events=["own", "encoded-3000002", "encoded-3000001"], has_more_events=has_more)
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(request), request_page()], fake)
    x.data = {"chat": {"conversations": {CONVERSATION: {"top": saved, "segments": []}}}}
    events = poll(x).events
    gap = "[earlier messages not shown] " if saved is None and has_more else ""
    assert [item.text for item in events] == ["[message request] " + gap + "private &amp; text",
                                            "[message request] private &amp; text"]
    assert x.chat.read_state(CONVERSATION)["top"] == "3000003"


@pytest.mark.parametrize("priority_count", [0, 9, 12])
def test_ten_active_requests_limit_defers_decoding_and_top_until_next_poll(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch,
                                                                       priority_count: int) -> None:
    requests = [message_request(conversation_id=f"1000002-{1000010 + index}", sender_id=str(1000010 + index),
                                message_events=[f"event-{index}"]) for index in range(12)]
    fake = FakeChatCrypto({f"event-{index}": message(str(3000010 + index), sender_id=str(1000010 + index))
                           for index in range(12)})
    # A request with two messages still consumes only one of the ten slots.
    requests[0]["message_events"].append("extra")
    fake.messages["extra"] = message("3000009", sender_id="1000010")
    priority, filtered = requests[:priority_count], requests[priority_count:]
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(*priority), *([request_page(*filtered)] if priority_count < 10 else []),
        conversations(has_message_requests=True), request_page(*priority), request_page(*filtered)], fake)
    first = poll(x)
    assert len(first.events) == 11 and len({item.conversation_id for item in first.events}) == 10
    assert len(transport.calls) == (4 if priority_count < 10 else 3)
    assert len(x.chat.data["requests"]) == 12
    assert all(f"1000002:{1000010 + index}" not in x.chat.data["conversations"] for index in (10, 11))
    assert not any(value == [f"event-{index}"] for name, value in fake.calls if name == "decrypt" for index in (10, 11))
    second = poll(x)
    assert [item.event_id for item in second.events] == ["3000020", "3000021"]
    assert query(transport, len(transport.calls) - 1)["inbox_type"] == ["low_quality"] and not transport.responses


@pytest.mark.parametrize("status", [200, 404])
@pytest.mark.parametrize("cached", [False, True])
def test_reply_gets_keys_then_accepts_checkpoints_and_sends_using_scope_user(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch,
                                                                         status: int, cached: bool) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), *([] if cached else [public()]),
        response({}, status), response({"data": {}}), response({"data": {}}), response({})])
    assert x.chat.ready()
    if cached:
        x.chat.public_keys[SCOPE.user_id] = [{"public_key_version": "1", "public_key": "fictional-public-key"}]
    x.chat.data.update({"requests": {CONVERSATION: "4000001"}, "accepted": ["4000001"]})
    checkpoints: list[tuple[Json, int, int]] = []
    x.media_checkpoint = lambda: checkpoints.append((deepcopy(x.data), len(transport.calls), fake.counter))
    assert not x.execute(send(), SCOPE).error
    assert checkpoints[0][0]["chat"]["requests"] == {} and checkpoints[0][2] == 0
    assert checkpoints[0][1] == (2 if cached else 3)
    assert not x.execute(send("again"), SCOPE).error
    x.conversation_done(SCOPE)
    paths = [urlsplit(call[1]).path for call in transport.calls]
    assert paths == ["/2/users/1000002/public_keys", *([] if cached else ["/2/users/1000003/public_keys"]),
        "/2/chat/message_requests/1000003/accept", f"/2/chat/conversations/{API_CONVERSATION}/messages",
        f"/2/chat/conversations/{API_CONVERSATION}/messages", f"/2/chat/conversations/{API_CONVERSATION}/read"]
    assert x.chat.data["accepted"] == ["4000001"] and not transport.responses


def test_empty_public_keys_are_not_cached_and_reply_can_succeed_later(tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), response({"data": []}), public(),
        response({}), response({"data": {}})])
    x.chat.data["requests"] = {CONVERSATION: "1000003"}
    refused = x.execute(send(), SCOPE)
    assert refused.error and refused.cost_usd == 0
    assert refused.data == "This person has not set up X Chat, so an encrypted reply is not possible"
    assert SCOPE.user_id not in x.chat.public_keys and len(transport.calls) == 2 and fake.counter == 0
    assert x.chat.data["requests"] == {CONVERSATION: "1000003"}
    x.conversation_done(SCOPE)
    assert len(transport.calls) == 2
    assert not x.execute(send(), SCOPE).error and not x.chat.data["requests"]
    assert len(transport.calls) == 5 and not transport.responses


@pytest.mark.parametrize("failure", [response({"detail": "refused"}, 403), response({}, 500), TransportError("offline")])
def test_accept_failure_never_encrypts_or_sends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              failure: HttpResponse | Exception) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), public(), failure])
    x.chat.data["requests"] = {CONVERSATION: "1000003"}
    with pytest.raises(XError) as caught:
        x.execute(send(), SCOPE)
    assert not caught.value.writes and caught.value.cost_usd == 0 and fake.counter == 0
    assert len(transport.calls) == 3 and x.chat.data["requests"] == {CONVERSATION: "1000003"}


def test_crash_after_accept_restarts_with_pending_request_and_404_completes(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), public(), response({})])
    store = StateStore(tmp_path / "state")
    store.data["adapter_data"]["x"] = {"chat": {"requests": {CONVERSATION: "4000001"}, "accepted": ["4000001"]}}
    store.save()
    x.data = deepcopy(store.data["adapter_data"]["x"])

    def crash() -> None:
        raise OSError("simulated crash before checkpoint")

    x.media_checkpoint = crash
    with pytest.raises(OSError):
        x.execute(send(), SCOPE)
    assert fake.counter == 0 and len(transport.calls) == 3
    restored, retried, _ = platform(tmp_path, monkeypatch, [public(), public(), response({}, 404), response({"data": {}})])
    restored.data = StateStore(tmp_path / "state").data["adapter_data"]["x"]
    assert restored.chat.data["requests"] == {CONVERSATION: "4000001"}
    assert not restored.execute(send(), SCOPE).error and not restored.chat.data["requests"]
    assert urlsplit(retried.calls[2][1]).path == "/2/chat/message_requests/1000003/accept"


@pytest.mark.parametrize("has_requests", [False, True])
def test_request_accepted_in_x_app_is_cleared_checkpointed_and_can_be_marked_read(tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch,
                                                                             has_requests: bool) -> None:
    other = "1000002:1000004"
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        conversations(conversation(API_CONVERSATION, newest_event_id="3000002", unread=True),
                      has_message_requests=has_requests),
        *([request_page(), request_page()] if has_requests else []), response({})])
    x.chat.data["requests"] = {CONVERSATION: "1000003", other: "1000004"}
    x.chat.read_state(CONVERSATION)["top"] = "3000001"
    snapshots: list[Json] = []
    x.media_checkpoint = lambda: snapshots.append(deepcopy(x.data))
    assert poll(x).reached_cursor
    assert x.chat.data["requests"] == {other: "1000004"}
    assert snapshots[-1]["chat"]["requests"] == {other: "1000004"}
    assert x.chat.read_state(CONVERSATION)["top"] == "3000001"
    x.conversation_done(SCOPE)
    assert transport.calls[-1][0] == "POST"
    assert urlsplit(transport.calls[-1][1]).path == f"/2/chat/conversations/{API_CONVERSATION}/read"
    assert not any(urlsplit(call[1]).path.endswith("/accept") for call in transport.calls)
    assert not transport.responses


@pytest.mark.parametrize("inbox", ["you_may_know", "low_quality"])
def test_normal_conversation_still_listed_as_request_remains_unaccepted(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch,
                                                                     inbox: str) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message()})
    request = request_page(message_request())
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        conversations(conversation(API_CONVERSATION), has_message_requests=True),
        request if inbox == "you_may_know" else request_page(),
        request if inbox == "low_quality" else request_page()], fake)
    x.chat.data["requests"] = {CONVERSATION: "4000001"}
    x.chat.read_state(CONVERSATION)["top"] = "3000001"
    snapshots: list[Json] = []
    x.media_checkpoint = lambda: snapshots.append(deepcopy(x.data))
    assert not poll(x).events
    assert x.chat.data["requests"] == {CONVERSATION: "1000003"}
    assert snapshots[-1]["chat"]["requests"] == {CONVERSATION: "1000003"}
    x.conversation_done(SCOPE)
    assert all(call[0] == "GET" for call in transport.calls) and not transport.responses


def test_accepted_request_shares_top_with_normal_reads_and_plaintext_rendering(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000001": plain(), "encoded-3000002": plain("3000002"),
                           "encoded-3000003": ChatCryptoError("decryption")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        request_page(message_request()), request_page(), public(), response({}), response({"data": {}}),
        conversations(conversation(newest_event_id="3000003", unread=True)),
        page("3000003", "p2"), page("3000002", "p1"), page("3000001")], fake)
    assert [item.event_id for item in poll(x).events] == ["3000001"]
    assert not x.execute(send(), SCOPE).error
    assert poll(x).reached_cursor
    result = x.execute(open_call(10), Scope("main"))
    assert [item.event_id for item in result.events] == ["3000003", "3000002"]
    assert [item.text for item in result.events] == ["[message could not be decrypted]", "[not encrypted] private &amp; text"]
    assert x.chat.read_state(CONVERSATION)["top"] == "3000003" and not transport.responses


@pytest.mark.parametrize("respond", [False, True])
def test_heartbeat_request_private_session_reply_and_second_wake_are_idempotent(runtime: RuntimeFactory,
                                                                             tmp_path: Path,
                                                                             monkeypatch: pytest.MonkeyPatch,
                                                                             caplog: pytest.LogCaptureFixture,
                                                                             respond: bool) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000001": plain(text="private-heartbeat-marker")})
    replies = [response({}), public(), conversations(has_message_requests=True), request_page(message_request()), request_page()]
    if respond:
        replies.extend([public(), response({}), response({"data": {}}), response({})])
    replies.extend([response({}), conversations(has_message_requests=True), request_page(message_request()), request_page()])
    x, transport, _ = platform(tmp_path / "credentials", monkeypatch, replies, fake)
    script = [ChatResult(), reply("x_dm_reply", text="encrypted-reply-marker"), ChatResult()] if respond else [ChatResult(), ChatResult()]
    run = runtime(adapter=x, script=script)
    result = run.engine.run(NOW)
    assert result.sessions == 2 and result.new_events == 1 and result.main_completed
    assert sessions(run.provider) == (["main", f"dm:x:{CONVERSATION}", f"dm:x:{CONVERSATION}"] if respond else
                                      ["main", f"dm:x:{CONVERSATION}"])
    assert "private-heartbeat-marker" not in json.dumps(run.provider.calls[0][0])
    assert "[message request] private-heartbeat-marker" in json.dumps(run.provider.calls[1][0])
    paths = [urlsplit(call[1]).path for call in transport.calls]
    assert sum(path.endswith("/accept") for path in paths) == int(respond)
    assert sum(path.endswith("/messages") for path in paths) == int(respond)
    assert sum(path.endswith("/read") for path in paths) == int(respond)
    if respond:
        assert paths[5:8] == ["/2/users/1000003/public_keys", "/2/chat/message_requests/1000003/accept",
                              f"/2/chat/conversations/{API_CONVERSATION}/messages"]
    assert not run.store.data["pending"] and len(run.store.data["seen"]) == 1
    assert any(record.get("payload", {}).get("text") == "[message request] private-heartbeat-marker"
               for record in ledger_records(run))
    second = run.engine.run(NOW + timedelta(minutes=10))
    assert second.sessions == 1 and second.new_events == 0
    assert len(run.store.data["seen"]) == 1 and not run.store.data["pending"] and not transport.responses
    assert "private-heartbeat-marker" not in caplog.text and "encrypted-reply-marker" not in caplog.text
