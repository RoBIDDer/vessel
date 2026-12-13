"""M10 metadata discovery, paid single-event reads and durable unread segments."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.conftest import NOW
from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.clock import EventClock
from tests.fakes.transport import response
from tests.test_x_chat import CONVERSATION, SCOPE, conversation, conversations, encrypted, message, platform, poll, public, query, send
from vessel.adapters.x.chat import KEY_RETRY_EVENTS
from vessel.adapters.x.adapter import XAdapter
from vessel.adapters.x.chat_crypto import ChatCryptoError
from vessel.adapters.x.errors import XError
from vessel.adapters.x.time import event_time
from vessel.http import HttpResponse, TransportError
from vessel.types import Json, Scope, ToolCall


def snowflake(days_ago: int = 0) -> str:
    at = NOW - timedelta(days=days_ago)
    return str((int(at.timestamp() * 1000) - 1288834974657) << 22)


def seed(x: XAdapter, *, top: str | None = "3000000", segments: list[Json] | None = None,
         newest: str = "3000009", unread: bool = True) -> None:
    x.data = {"chat": {"first_sync_start": (NOW - timedelta(days=1)).isoformat(),
        "listing": [{"conversation": CONVERSATION, "participant": "1000003", "newest_event_id": newest, "unread": unread}],
        "conversations": {CONVERSATION: {"top": top, "segments": deepcopy(segments or [])}}}}


def page(identity: str | None, token: str | None = None, **meta: object) -> HttpResponse:
    return response({"data": [encrypted(identity)] if identity else [],
                     "meta": {**({"next_token": token} if token else {}), **meta}})


def open_call(count: int = 1, conversation_id: str = CONVERSATION) -> ToolCall:
    return ToolCall("open", "x_dm_open", {"conversation": conversation_id, "count": count})


def more_call(count: int = 1) -> ToolCall:
    return ToolCall("more", "x_dm_read_more", {"conversation_id": CONVERSATION, "recipient_id": SCOPE.user_id, "count": count})


def test_event_time_uses_snowflake_timestamp() -> None:
    assert event_time(snowflake()) == NOW
    assert event_time(snowflake(2)) == NOW - timedelta(days=2)


def test_poll_lists_pages_and_requests_without_any_events_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                             caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        conversations(conversation(newest_event_id=snowflake(), unread=True), has_more=True, next_token="list-2"),
        conversations(conversation("fake-group", type="group"), has_message_requests=True),
        response({"data": []}), response({"data": []})])
    result = poll(x, max_cost=0)
    assert result.reached_cursor and not result.events and result.cost_usd == 0
    assert len(transport.calls) == 5 and not transport.responses
    assert all(not urlsplit(call[1]).path.endswith("/events") for call in transport.calls)
    for index in (1, 2):
        assert query(transport, index)["unread_only"] == ["true"]
        assert "start_time" not in query(transport, index)
    assert query(transport, 2)["pagination_token"] == ["list-2"]
    assert "action=x_chat_group_skipped" in caplog.text
    assert len(x.private_listing()) == 1
    x.private_listing()[0]["participant"] = "changed"
    assert x.private_listing()[0]["participant"] == "1000003"


@pytest.mark.parametrize("participants,expected", [
    (["1000003"], "1000003"),
    (["1000002", "1000003"], "1000003"),
    (["1000003", "1000002"], "1000003"),
    (["1000002", "1000004", "1000003"], "1000004"),
    (None, "1000003"), ([], "1000003"), (["1000002"], "1000003"),
])
def test_poll_resolves_direct_participant_or_falls_back_to_conversation_id(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
        participants: list[str] | None, expected: str) -> None:
    caplog.set_level(logging.INFO)
    item = conversation(newest_event_id=snowflake(), unread=True)
    if participants is None:
        del item["participant_ids"]
    else:
        item["participant_ids"] = participants
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(item)])
    assert poll(x).reached_cursor
    assert [(entry["conversation"], entry["participant"]) for entry in x.private_listing()] == [
        (CONVERSATION, expected)]
    assert "action=x_chat_group_skipped" not in caplog.text
    assert "action=x_chat_conversation_skipped" not in caplog.text
    assert len(transport.calls) == 2 and not transport.responses
    assert all(not urlsplit(call[1]).path.endswith("/events") for call in transport.calls)


@pytest.mark.parametrize("kind", ["group", "GROUP", "GrOuP"])
def test_poll_skips_groups_by_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  caplog: pytest.LogCaptureFixture, kind: str) -> None:
    caplog.set_level(logging.INFO)
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(
        conversation(type=kind, newest_event_id=snowflake(), unread=True))])
    assert poll(x).reached_cursor
    assert not x.chat.data["listing"] and not x.private_listing()
    assert f"action=x_chat_group_skipped conversation={CONVERSATION}" in caplog.text
    assert "action=x_chat_conversation_skipped" not in caplog.text


@pytest.mark.parametrize("identity", ["1000002", "1000002:1000002"])
def test_poll_skips_unresolved_participant_and_continues_listing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
        identity: str) -> None:
    caplog.set_level(logging.INFO)
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(
        conversation(identity, participant_ids=["1000002"], newest_event_id=snowflake(), unread=True),
        conversation(newest_event_id=snowflake(), unread=True))])
    assert poll(x).reached_cursor
    assert [entry["conversation"] for entry in x.chat.data["listing"]] == [CONVERSATION]
    assert x.private_listing()[0]["participant"] == "1000003"
    assert f"action=x_chat_conversation_skipped conversation={identity}" in caplog.text
    assert "action=x_chat_group_skipped" not in caplog.text


@pytest.mark.parametrize("top,newest,unread,segments,listed", [
    ("3000001", "3000002", True, [], True),
    ("3000001", "3000002", False, [], False),
    ("3000001", "3000001", True, [], False),
    ("3000001", "2999999", True, [], False),
    ("3000001", "3000001", False, [{"token": "older", "floor": None, "floor_time": NOW.isoformat()}], True),
    (None, snowflake(2), True, [], False),
    (None, snowflake(1), True, [], True),
    (None, snowflake(), True, [], True),
])
def test_listing_conditions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, top: str | None, newest: str,
                            unread: bool, segments: list[Json], listed: bool) -> None:
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(
        conversation(newest_event_id=newest, unread=unread))])
    seed(x, top=top, newest=newest, unread=unread, segments=segments)
    x.chat.data["listing"] = []
    assert poll(x).reached_cursor
    assert bool(x.private_listing()) is listed
    if listed:
        item = x.private_listing()[0]
        assert item["newest_at"] == event_time(newest).isoformat()
        assert item["earlier_unread"] is bool(segments)


@pytest.mark.parametrize("saved_listing", [False, True])
@pytest.mark.parametrize("unread", [False, True])
def test_pending_segment_survives_an_empty_unread_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     saved_listing: bool, unread: bool) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations()])
    segments = [{"token": "older", "floor": "2999999", "floor_time": None}]
    seed(x, unread=unread, segments=segments)
    if not saved_listing:
        x.chat.data["listing"] = []
    assert poll(x).reached_cursor
    listing = x.private_listing()
    assert len(listing) == 1 and listing[0]["conversation"] == CONVERSATION
    assert listing[0]["participant"] == "1000003" and listing[0]["earlier_unread"]
    assert x.chat.read_state(CONVERSATION)["segments"] == segments
    assert len(transport.calls) == 2 and not transport.responses


def test_unopened_unread_activity_is_removed_when_absent_from_next_list(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(
        conversation(newest_event_id="3000009", unread=True)), conversations()])
    seed(x)
    x.chat.data["listing"] = []
    assert poll(x).reached_cursor
    assert x.private_listing()[0]["conversation"] == CONVERSATION
    assert poll(x).reached_cursor
    assert not x.chat.data["listing"] and not x.private_listing()
    assert x.chat.read_state(CONVERSATION) == {"top": "3000000", "segments": []}
    result = x.execute(open_call(), Scope("main"))
    assert result.error and result.data == "This conversation is not in this round's list"
    assert len(transport.calls) == 3 and not transport.responses


def test_poll_discovers_unread_activity_older_than_last_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    newest = snowflake(1)
    synced = NOW - timedelta(minutes=10)
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(
        conversation(newest_event_id=newest, unread=True))])
    seed(x, top=None, newest=newest)
    x.chat.data["listing"] = []
    x.chat.data["synced_at"] = synced.isoformat()
    assert event_time(newest) < synced
    assert poll(x).reached_cursor
    assert x.private_listing()[0]["newest_event_id"] == newest
    assert query(transport, 1)["unread_only"] == ["true"]
    assert "start_time" not in query(transport, 1)
    assert x.chat.data["synced_at"] == NOW.isoformat()
    assert x.chat.data["first_sync_start"] == (NOW - timedelta(days=1)).isoformat()
    assert len(transport.calls) == 2 and not transport.responses


def test_open_counts_visible_messages_spaces_calls_and_hides_all_bodies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    image = {"media_hash_key": "image-secret-marker", "filename": "picture-marker.png"}
    fake = FakeChatCrypto({"encoded-3000008": message("3000008", sender_id="1000002"),
        "encoded-3000007": message("3000007", text="private-body-marker", images=[image]),
        "encoded-3000006": ChatCryptoError("decryption")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page("3000009", "p8"), page("3000008", "p7"),
        page("3000007", "p6", conversation_key_events=["key-event"]), page("3000006", "p5")], fake)
    timer = EventClock()
    x.chat.clock, x.chat.sleep = timer.now, timer.sleep
    starts: list[float] = []
    request = x.client.request

    def timed_request(method: str, path: str, **kwargs: object) -> Json:
        result = request(method, path, **kwargs)
        if path.endswith("/events"):
            starts.append(timer.now())
        return result

    monkeypatch.setattr(x.client, "request", timed_request)
    seed(x)
    checkpoints = []
    x.media_checkpoint = lambda: checkpoints.append(deepcopy(x.data))
    result = x.execute(open_call(2), Scope("main"), max_cost=1)
    assert [item.event_id for item in result.events] == ["3000007", "3000006"]
    assert result.events[-1].text == "[message could not be decrypted]"
    assert result.data["read"] == 2 and result.cost_usd == pytest.approx(0.04)
    assert result.data["earlier_unread"] and "after this session ends" in result.data["message"]
    assert all(marker not in json.dumps(result.data) for marker in
               ("private-body-marker", "image-secret-marker", "picture-marker.png", "encoded-", "3000007"))
    assert all(query(transport, index)["max_results"] == ["1"] for index in range(1, 5))
    assert starts == [0, 1, 2, 3] and timer.sleeps == [1, 1, 1]
    assert ("decrypt", ["encoded-3000007", "key-event"]) in fake.calls
    assert len(checkpoints) == 4
    assert checkpoints[2]["chat"]["received"][0]["text"] == "private-body-marker"
    state = x.chat.read_state(CONVERSATION)
    assert state == {"top": "3000009", "segments": [{"token": "p5", "floor": "3000000", "floor_time": None}]}


def test_open_stops_at_top_and_migrates_string_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000002": message("3000002")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page("3000002", "old"), page("3000001", "unused")], fake)
    seed(x, newest="3000002")
    x.data["chat"]["conversations"][CONVERSATION] = "3000001"
    result = x.execute(open_call(10), Scope("main"), max_cost=1)
    assert len(result.events) == 1 and result.cost_usd == 0.02
    assert x.chat.read_state(CONVERSATION) == {"top": "3000002", "segments": []}
    assert len(transport.calls) == 3 and not result.data["earlier_unread"]


def test_first_read_uses_first_sync_created_at_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = NOW - timedelta(hours=24)
    fake = FakeChatCrypto({"encoded-3000002": message("3000002", created_at=first.isoformat())})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        response({"data": [encrypted("3000002", created_at=first.isoformat())], "meta": {"next_token": "old"}}),
        response({"data": [encrypted(created_at=(first - timedelta(microseconds=1)).isoformat())],
                  "meta": {"next_token": "unused"}})], fake)
    seed(x, top=None, newest=snowflake())
    result = x.execute(open_call(5), Scope("main"), max_cost=1)
    assert [event.event_id for event in result.events] == ["3000002"]
    assert result.cost_usd == 0.02 and len(transport.calls) == 3
    assert not x.chat.read_state(CONVERSATION)["segments"]


@pytest.mark.parametrize("count", [0, -1, True, 1.5, "2", None])
def test_invalid_counts_never_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: object) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [])
    seed(x)
    for call in (open_call(count), more_call(count)):
        with pytest.raises(ValueError):
            x.execute(call, Scope("main") if call.name == "x_dm_open" else SCOPE)
    assert not transport.calls


def test_missing_listing_and_zero_budget_are_rejected_without_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [])
    seed(x)
    result = x.execute(open_call(conversation_id="1000002:1000009"), Scope("main"))
    assert result.error and result.data == "This conversation is not in this round's list"
    assert x.execute(open_call(), Scope("main"), max_cost=0).error
    assert x.execute(more_call(), SCOPE, max_cost=0).error
    assert not transport.calls


def test_next_call_reads_new_activity_before_saved_segment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009"), "encoded-3000008": message("3000008"),
                           "encoded-3000007": message("3000007")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page("3000008", "p7"),
        page("3000009", "p8"), page("3000008", "unused"), page("3000007")], fake)
    seed(x, newest="3000008")
    assert len(x.execute(open_call(), Scope("main"), max_cost=1).events) == 1
    x.chat.data["listing"][0]["newest_event_id"] = "3000009"
    result = x.execute(more_call(2), SCOPE, max_cost=1)
    assert [event.event_id for event in result.events] == ["3000009", "3000007"]
    assert query(transport, 2).get("pagination_token") is None
    assert query(transport, 3)["pagination_token"] == ["p8"]
    assert query(transport, 4)["pagination_token"] == ["p7"]
    assert not x.chat.read_state(CONVERSATION)["segments"]


@pytest.mark.parametrize("status", [400, 403, 404])
def test_multiple_segments_drop_rejected_token_and_continue_newest_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                      caplog: pytest.LogCaptureFixture, status: int) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000005": message("3000005"), "encoded-3000003": message("3000003")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({}, status), page("3000005"), page("3000003")], fake)
    seed(x, top="3000009", unread=False, segments=[
        {"token": "invalid", "floor": "3000007", "floor_time": None},
        {"token": "middle", "floor": "3000004", "floor_time": None},
        {"token": "oldest", "floor": "3000000", "floor_time": None}])
    result = x.execute(more_call(10), SCOPE, max_cost=1)
    assert [event.event_id for event in result.events] == ["3000005", "3000003"]
    assert result.cost_usd == 0.02 and not x.chat.read_state(CONVERSATION)["segments"]
    assert [query(transport, i)["pagination_token"] for i in range(1, 4)] == [["invalid"], ["middle"], ["oldest"]]
    assert f"action=x_chat_segment_dropped conversation={CONVERSATION}" in caplog.text


def test_count_stop_inserts_newer_segment_ahead_of_existing_segments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009")})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), page("3000009", "newer")], fake)
    older = {"token": "older", "floor": "3000000", "floor_time": None}
    seed(x, top="3000007", segments=[older])
    result = x.execute(open_call(), Scope("main"), max_cost=1)
    assert result.data["read"] == 1
    assert x.chat.read_state(CONVERSATION)["segments"] == [
        {"token": "newer", "floor": "3000007", "floor_time": None}, older]


def test_first_read_segment_retains_first_sync_time_and_resumes_without_head_request(tmp_path: Path,
                                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009"), "encoded-3000008": message("3000008")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page("3000009", "older"), page("3000008")], fake)
    seed(x, top=None, newest=snowflake())
    x.execute(open_call(), Scope("main"), max_cost=1)
    assert x.chat.read_state(CONVERSATION)["segments"] == [{"token": "older", "floor": None,
        "floor_time": (NOW - timedelta(days=1)).isoformat()}]
    # Match the listing's latest event to the actual synthetic event before resuming.
    x.chat.data["listing"][0]["newest_event_id"] = "3000009"
    result = x.execute(more_call(), SCOPE, max_cost=1)
    assert [event.event_id for event in result.events] == ["3000008"]
    assert query(transport, 2)["pagination_token"] == ["older"]
    assert not x.chat.read_state(CONVERSATION)["segments"]


def test_event_http_oauth_retry_also_obeys_spacing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({}, 401),
        response({"access_token": "fictional-refreshed-token"}), page("3000009")], fake)
    timer = EventClock()
    x.chat.clock, x.chat.sleep = timer.now, timer.sleep
    seed(x)
    result = x.execute(open_call(), Scope("main"), max_cost=1)
    assert result.cost_usd == 0.01 and len(result.events) == 1
    assert timer.sleeps == [1] and len(transport.calls) == 4
    assert transport.calls[1][1] == transport.calls[3][1]


@pytest.mark.parametrize("identity", [CONVERSATION, CONVERSATION.replace(":", "-")])
def test_listing_ids_are_canonical_and_reads_use_hyphen_http_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               identity: str) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        conversations(conversation(identity, newest_event_id="3000009", unread=True)),
        page("3000009")], fake)
    seed(x)
    x.chat.data["listing"] = []
    poll(x)
    assert x.private_listing()[0]["conversation"] == CONVERSATION
    result = x.execute(open_call(), Scope("main"), max_cost=1)
    assert result.events[0].conversation_id == CONVERSATION
    assert urlsplit(transport.calls[2][1]).path == "/2/chat/conversations/" + CONVERSATION.replace(":", "-") + "/events"


def test_no_readable_messages_needs_no_key_or_event_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [])
    seed(x, unread=False)
    assert x.execute(more_call(), SCOPE).data == "No earlier unread messages"
    assert not transport.calls


def test_budget_stops_with_partial_results_and_checkpointed_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000008": message("3000008")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page("3000009", "p8"), page("3000008", "p7")], fake)
    seed(x)
    result = x.execute(open_call(10), Scope("main"), max_cost=0.025)
    assert result.data["read"] == 1 and result.data["budget_insufficient"]
    assert result.cost_usd == 0.02 and len(transport.calls) == 3
    assert x.chat.read_state(CONVERSATION)["segments"][0]["token"] == "p7"


def test_checkpoint_handoff_survives_failure_after_one_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000009": message("3000009", text="durable-marker")})
    x, _, _ = platform(tmp_path, monkeypatch, [public(), page("3000009", "p8"), TransportError("offline")], fake)
    seed(x)
    checkpoints = []
    x.media_checkpoint = lambda: checkpoints.append(deepcopy(x.data))
    with pytest.raises(XError) as caught:
        x.execute(open_call(2), Scope("main"), max_cost=1)
    assert caught.value.cost_usd == 0.02
    x.data = checkpoints[-1]
    recovered = x.unclaimed_events()
    assert recovered[0].text == "durable-marker"
    assert x.chat.read_state(CONVERSATION)["segments"][0]["token"] == "p8"
    x.acknowledge_events(recovered)
    assert not x.unclaimed_events()


def test_key_recovery_and_reconcile_share_spacing_and_fixed_price(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state")] * 3 + [None])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), page(None), page(None), public(), response({"data": {}}),
        response({"data": {}}, 201), page(None)], fake)
    timer = EventClock()
    x.chat.clock, x.chat.sleep = timer.now, timer.sleep
    assert x.price(send(images=["d0001"])) == pytest.approx(0.015 + x.prices["media_upload"] + 11 * 0.01)
    assert KEY_RETRY_EVENTS == 10
    assert x.execute(send(), SCOPE).cost_usd == 0.015
    names = [name for name, _ in fake.calls if name in {"encrypt_text", "decrypt", "key_change"}]
    assert names == ["encrypt_text", "decrypt", "encrypt_text", "decrypt", "encrypt_text", "key_change", "encrypt_text"]
    assert [query(transport, i)["max_results"] for i in (1, 2)] == [["1"], ["10"]]
    # Restore an uncertain outbound payload so reconciliation must request events.
    from vessel.adapters.x.chat import pending_key
    x.chat.data["pending"][pending_key(CONVERSATION, "reply", [])] = {
        "conversation_id": CONVERSATION, "payload": {"message_id": "not-present"}}
    assert x.chat.reconcile({"conversation_id": CONVERSATION, "text": "reply"}).status == "not_sent"
    assert query(transport, 6)["max_results"] == ["10"]
    assert timer.sleeps == [1, 1]
