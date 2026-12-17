"""Bounded group windows, fixed recipients and the real adapter's core handoff."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.groups import GROUP
from tests.fakes.telegram import OWNER, PERSON, TOKEN, ok, update
from tests.fakes.telegram_groups import BOT_ID, NEW_GROUP, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.fakes.transport import response
from tests.test_sessions import reply
from tests.test_telegram_send import parts
from tests.test_telegram_core import records, starts
from vessel.adapters.telegram import TelegramAdapter, TelegramError, groups
from vessel.config import InstanceConfig
from vessel.core.heartbeat import event_data
from vessel.core.prompt import group_message_body
from vessel.core.session import Limits
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, InboundEvent, Json, ProviderError, Scope, ToolCall


def open_group(platform: TelegramAdapter, *, identity: str = GROUP, **args: object) -> tuple[InboundEvent, ...]:
    result = platform.execute(ToolCall("open", "telegram_group_open", {"group": identity, **args}), Scope("main"))
    assert not result.error and result.opened[0].kind == "group" and not result.events
    return platform.group_messages(Scope("group", "telegram", identity))


def test_windows_merge_context_and_incidental_mentions_only_complete_when_done(tmp_path: Path) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, mention=i in {2, 4, 8})) for i in range(1, 10)]])
    platform = group_adapter(tmp_path, transport)
    platform.collect(NOW)
    scope = Scope("group", "telegram", GROUP)
    # Opening the same group again replaces the old selection without marking anything seen.
    first = platform.execute(ToolCall("first", "telegram_group_open", {"group": GROUP, "count": 0, "mentions": 1,
        "before": 0, "after": 0}), Scope("main"))
    assert first.data["mentions"] == 1 and first.data["earlier_mentions"] == 2
    second = platform.execute(ToolCall("second", "telegram_group_open", {"group": GROUP, "count": 2, "mentions": 2,
        "before": 2, "after": 1, "note": "my note"}), Scope("main"))
    assert second.data == {"messages": 8, "unread_remaining": 1, "mentions": 3, "earlier_mentions": 0, "muted": False,
        "message": "This group will be processed after this session ends"}
    assert second.opened[0].note == "my note"
    events = platform.group_messages(scope)
    assert [item.raw["label"] for item in events] == [str(i) for i in (2, 3, 4, 5, 6, 7, 8, 9)]
    assert len({item.event_id for item in events}) == len(events) and all(item.is_group for item in events)
    assert not any(item.raw["gap"] for item in events)
    assert platform.group_listing()[0]["mentions"] == 3
    assert platform.groups.message(GROUP, "2") is not None
    platform.groups.data(NOW)["groups"][GROUP]["dropped"] = 4
    platform.conversation_done(scope)
    remaining, = platform.group_listing()
    assert remaining["unread"] == 1 and remaining["mentions"] == remaining["dropped"] == 0
    assert remaining["newest_mention_at"] is None
    assert not platform.groups.windows


def test_topic_boundaries_order_gaps_and_zero_context(tmp_path: Path) -> None:
    items = [group_message(i, mention=i in {2, 6, 8}, thread=5 if i < 8 else 7) for i in range(1, 10)]
    transport = GroupTransport([[update(i, item=item) for i, item in enumerate(items, 1)]])
    platform = group_adapter(tmp_path, transport)
    events = open_group(platform, count=0, mentions=3, before=0, after=0)
    assert [item.raw["label"] for item in events] == ["2", "6", "8"]
    assert [item.raw["gap"] for item in events] == [False, True, True]
    scope = Scope("group", "telegram", GROUP)
    result = platform.execute(ToolCall("read", "telegram_group_read", {"message": "6", "before": 100, "after": 100}), scope)
    assert [item.raw["label"] for item in result.events] == ["1", "3", "4", "5", "7"]
    assert all(item.raw["label"] not in {"8", "9"} for item in result.events)
    assert platform.execute(ToolCall("again", "telegram_group_read", {"message": "6", "before": 100, "after": 100}), scope).data == {
        "read": 0, "message": "Nothing more in that range"}


def test_actual_window_limit_and_new_messages_after_open_remain_pending_until_shown(tmp_path: Path) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, mention=i == 150))
                                 for i in range(start, start + 100)] for start in (1, 101, 201)])
    platform = group_adapter(tmp_path, transport)
    events = open_group(platform, count=0, before=100, after=100)
    assert [item.raw["label"] for item in events] == [str(i) for i in range(50, 251)]
    transport.pages.append([update(301, item=group_message(301))])
    scope = Scope("group", "telegram", GROUP)
    result = platform.execute(ToolCall("read", "telegram_group_read", {"message": "150", "before": 100, "after": 100}), scope)
    assert not result.events and result.data["read"] == 0
    platform.conversation_done(scope)
    assert platform.group_listing()[0]["mentions"] == 1
    assert platform.group_listing()[0]["unread"] == 100
    assert open_group(platform, count=0, before=0, after=0)[0].raw["label"] == "301"


def test_new_incidental_mention_becomes_replyable_and_photo_source_is_durable(tmp_path: Path) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path, transport)
    open_group(platform, before=0, after=0)
    transport.pages.append([update(2, item=group_message(2, photo=[{"file_id": "photo-large", "width": 5, "height": 6}]))])
    scope = Scope("group", "telegram", GROUP)
    result = platform.execute(ToolCall("read", "telegram_group_read", {"message": "1", "before": 0, "after": 100}), scope)
    assert [item.raw["label"] for item in result.events] == ["2"]
    assert result.events[0].raw["media"] == [{"kind": "telegram_photo", "conversation_id": GROUP,
        "event_id": GROUP + ":2", "file_id": "photo-large", "group": True}]
    assert not platform.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "2", "text": "answer"}), scope).error
    platform.conversation_done(scope)
    assert not platform.group_listing()


@pytest.mark.parametrize("name,args", [
    ("telegram_group_list", {"group": GROUP}),
    ("telegram_group_mute", {"group": GROUP}),
    ("telegram_group_mute", {"muted": True}),
    ("telegram_group_mute", {"group": int(GROUP), "muted": True}),
    ("telegram_group_mute", {"group": "-01", "muted": False}),
    ("telegram_group_mute", {"group": GROUP, "muted": 1}),
    ("telegram_group_mute", {"group": GROUP, "muted": "false"}),
    ("telegram_group_open", {"group": GROUP, "count": -1}),
    ("telegram_group_open", {"group": GROUP, "count": 101}),
    ("telegram_group_open", {"group": GROUP, "count": True}),
    ("telegram_group_open", {"group": GROUP, "mentions": 0}),
    ("telegram_group_open", {"group": GROUP, "mentions": 51}),
    ("telegram_group_open", {"group": GROUP, "mentions": True}),
    ("telegram_group_open", {"group": GROUP, "before": -1}),
    ("telegram_group_open", {"group": GROUP, "after": 101}),
    ("telegram_group_open", {"group": GROUP, "note": "x" * 501}),
    ("telegram_group_read", {"message": "1", "before": False, "after": 1}),
    ("telegram_group_read", {"message": "1", "before": 1}),
    ("telegram_group_read", {"mention": "1", "before": 0, "after": 0}),
    ("telegram_group_read", {"message": "0", "before": 1, "after": 1}),
    ("telegram_group_read", {"message": 1, "before": 1, "after": 1}),
    ("telegram_group_reply", {"mention": "1", "text": "hello"}),
    ("telegram_group_reply", {"reply_to": None, "text": "hello"}),
    ("telegram_group_reply", {"reply_to": "01", "text": "hello"}),
    ("telegram_group_reply", {"reply_to": "１", "text": "hello"}),
    ("telegram_group_reply", {"reply_to": "-1", "text": "hello"}),
    ("telegram_group_reply", {"reply_to": 1, "text": "hello"}),
    ("telegram_group_reply", {"reply_to": "1", "text": "😀" * 2049}),
    ("telegram_group_reply", {"reply_to": "1", "text": "😀" * 513, "images": ["d1"]}),
    ("telegram_group_reply", {"reply_to": "1", "images": ["d1"] * 11}),
    ("telegram_group_reply", {"reply_to": "1", "text": ""}),
])
def test_group_tool_validation_is_strict(tmp_path: Path, name: str, args: Json) -> None:
    platform = group_adapter(tmp_path, GroupTransport())
    assert platform.validate(ToolCall("bad", name, args)) is not None


def test_wrong_group_unshown_message_and_wrong_scope_fail_but_read_group_can_reopen(tmp_path: Path) -> None:
    transport = GroupTransport([[update(1, item=group_message(1)), update(2, item=group_message(2, group=OTHER_GROUP))]])
    platform = group_adapter(tmp_path, transport, configured=[GROUP, OTHER_GROUP])
    open_group(platform, before=0, after=0)
    scope = Scope("group", "telegram", GROUP)
    for label in ("2", "999"):
        assert platform.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": label, "text": "hello"}), scope).error
    assert platform.execute(ToolCall("wrong", "telegram_group_open", {"group": NEW_GROUP}), Scope("main")).data == (
        "Unknown Telegram group; choose a listed group")
    assert platform.execute(ToolCall("wrong", "telegram_group_open", {"group": GROUP}), scope).error
    assert platform.execute(ToolCall("wrong", "telegram_group_reply", {"reply_to": "1", "text": "hello"}), Scope("main")).error
    assert platform.execute(ToolCall("wrong", "telegram_group_reply", {"reply_to": "1", "text": "hello",
        "conversation_id": OTHER_GROUP}), scope).error
    platform.conversation_done(scope)
    assert platform.execute(ToolCall("direct", "telegram_group_reply", {"text": "hello"}), scope).error
    reopened = platform.execute(ToolCall("open", "telegram_group_open", {"group": GROUP}), Scope("main"))
    assert not reopened.error and reopened.data["messages"] == 1 and reopened.data["mentions"] == 0
    assert platform.groups.message(GROUP, "1") is None
    assert platform.group_messages(scope)[0].raw["label"] == "1"
    assert not any("/send" in call[1] for call in transport.calls)
    specs = [tool for tool in platform.public_tools() + platform.group_tools() if "_group_" in tool.name]
    assert len(specs) == 5 and all(tool.price_usd == 0 for tool in specs)
    assert next(tool for tool in specs if tool.name.endswith("reply")).writes


def test_listing_is_body_free_owner_first_and_names_are_sanitized(tmp_path: Path) -> None:
    transport = GroupTransport([[update(1, item=group_message(1, person=OWNER,
        chat={"id": int(GROUP), "type": "group", "title": "A\n\x00" + "x" * 100})),
        update(2, item=group_message(2, group=OTHER_GROUP))]])
    platform = group_adapter(tmp_path, transport, configured=[GROUP, OTHER_GROUP])
    platform.owner_id = OWNER
    platform.collect(NOW)
    previous_calls = len(transport.calls)
    listing = platform.group_listing()
    assert len(transport.calls) == previous_calls
    assert [item["conversation"] for item in listing] == [GROUP, OTHER_GROUP]
    assert listing[0]["owner_mentioned"] and not listing[1]["owner_mentioned"]
    assert len(listing[0]["title"]) == 64 and "\n" not in listing[0]["title"]
    assert "group-body-marker" not in json.dumps(listing)


def test_anonymous_sender_never_verifies_owner_even_with_numeric_collision(
        tmp_path: Path, config: InstanceConfig) -> None:
    transport = GroupTransport([[update(item=group_message(person=OWNER,
        sender_chat={"id": -int(OWNER), "title": "A" * 100}))]])
    platform = group_adapter(tmp_path, transport)
    platform.owner_id = OWNER
    events = open_group(platform)
    assert not platform.group_listing()[0]["owner_mentioned"] and not platform.group_listing()[0]["owner_active"]
    rendered = group_message_body([event_data(event) for event in events], replace(config, owner={"telegram": OWNER}))
    assert " (anonymous)" in rendered and "(owner" not in rendered


@pytest.mark.parametrize("count", [0, 1, 2])
def test_all_send_methods_reply_under_mention_in_original_topic_and_record_own_message(tmp_path: Path, count: int) -> None:
    transport = GroupTransport([[update(item=group_message(thread=8))]])
    platform = group_adapter(tmp_path, transport)
    open_group(platform)
    result = platform.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "answer",
        "images": [f"d{i}" for i in range(count)]}), Scope("group", "telegram", GROUP))
    assert not result.error and set(platform.data.get("contacts", {})) == set()
    expected = {"message_id": 1, "allow_sending_without_reply": True}
    if count:
        decoded = {item.get_param("name", header="content-disposition"): item for item in parts(transport)}
        assert json.loads(decoded["reply_parameters"].get_payload(decode=True)) == expected
        assert decoded["chat_id"].get_payload(decode=True).decode() == GROUP
        assert decoded["message_thread_id"].get_payload(decode=True).decode() == "8"
    else:
        assert transport.body() == {"chat_id": GROUP, "reply_parameters": expected, "message_thread_id": 8, "text": "answer"}
    stored = platform.groups.data(NOW)["groups"][GROUP]["messages"]
    own = next(item for item in stored if item["own"])
    assert own["author_id"] == BOT_ID and own["thread_id"] == 8 and not own["mention"]
    prefix = '[replying to 1 by Example Person (@example_person): "@example_bot group-body-marker"]\n'
    assert own["text"] == prefix + "answer" + ("\n[image]" if count else "")
    assert own["message_id"] == (result.data["message_id"][0] if count == 2 else result.data["message_id"])


@pytest.mark.parametrize("says,status,expected,outcome,seconds", [
    ("not enough rights", 400, "target_stop", "not_sent", 86400),
    ("CHAT_WRITE_FORBIDDEN", 400, "target_stop", "not_sent", 86400),
    ("kicked", 403, "target_stop", "not_sent", 86400),
    ("flood", 429, "target_stop", "not_sent", 17),
    ("server", 503, "unknown", "unknown", None),
])
def test_group_error_table_and_new_paths_redact_tokens(tmp_path: Path, says: str, status: int,
        expected: str, outcome: str, seconds: int | None) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    transport.queue("sendMessage", response({"ok": False, "description": says + " " + TOKEN,
        "parameters": {"retry_after": 17}}, status))
    platform = group_adapter(tmp_path, transport)
    open_group(platform)
    with pytest.raises(TelegramError) as caught:
        platform.execute(ToolCall("send", "telegram_group_reply", {"reply_to": "1", "text": "hello"}), Scope("group", "telegram", GROUP))
    signal = platform.classify_error(caught.value)
    assert (signal.kind, signal.outcome) == (expected, outcome)
    assert signal.target == (GROUP if expected == "target_stop" else None)
    assert signal.until == (NOW + timedelta(seconds=seconds) if seconds else None)
    assert TOKEN not in signal.says + caught.value.says + str(caught.value)


def test_migration_error_routes_next_request_to_new_id_and_keeps_open_state(tmp_path: Path) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    transport.queue("sendMessage", response({"ok": False, "description": TOKEN,
        "parameters": {"migrate_to_chat_id": int(NEW_GROUP)}}, 400))
    platform = group_adapter(tmp_path, transport)
    open_group(platform)
    scope = Scope("group", "telegram", GROUP)
    call = ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "hello"})
    with pytest.raises(TelegramError) as caught:
        platform.execute(call, scope)
    signal = platform.classify_error(caught.value)
    assert signal.kind == "none" and signal.outcome == "not_sent" and TOKEN not in signal.says
    assert platform.groups.data(NOW)["aliases"][NEW_GROUP] == GROUP
    assert platform.groups.message(GROUP, "1") is not None
    platform.execute(call, scope)
    assert transport.body()["chat_id"] == NEW_GROUP
    assert groups.load(platform.groups.path, NOW, dry_run=True)["aliases"][NEW_GROUP] == GROUP


@pytest.mark.parametrize("configured,canonical", [
    ([NEW_GROUP], NEW_GROUP), ([GROUP, NEW_GROUP], NEW_GROUP), ([GROUP], GROUP),
])
def test_saved_migration_alias_respects_configured_ids_after_restart_through_reply(
        tmp_path: Path, configured: list[str], canonical: str) -> None:
    collector = group_adapter(tmp_path, GroupTransport([
        [update(item=group_message(migrate_to_chat_id=int(NEW_GROUP)))],
    ]))
    collector.collect(NOW)
    assert groups.load(collector.groups.path, NOW, dry_run=True)["aliases"][NEW_GROUP] == GROUP

    transport = GroupTransport([[update(2, item=group_message(10, group=NEW_GROUP, thread=8))]])
    platform = group_adapter(tmp_path, transport, configured=configured)
    platform.collect(NOW)
    data = platform.groups.data(NOW)
    assert [item["message_id"] for item in data["groups"][canonical]["messages"]] == [10]
    assert [item["conversation"] for item in platform.group_listing()] == [canonical]
    assert NEW_GROUP not in data["seen"]
    if canonical == NEW_GROUP:
        assert not data["groups"][GROUP]["messages"]

    transport = GroupTransport()
    restarted = group_adapter(tmp_path, transport, configured=configured)
    events = open_group(restarted, identity=canonical, before=0, after=0)
    assert [(event.conversation_id, event.event_id) for event in events] == [(canonical, NEW_GROUP + ":10")]
    sent = restarted.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "10", "text": "answer"}),
                             Scope("group", "telegram", canonical))
    assert not sent.error and transport.calls[-1][1].endswith("/sendMessage")
    assert transport.body() == {"chat_id": NEW_GROUP,
        "reply_parameters": {"message_id": 10, "allow_sending_without_reply": True},
        "message_thread_id": 8, "text": "answer"}


def test_sent_file_failure_is_success_and_does_not_log_body_or_secret(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]))
    open_group(platform)

    def fail(*args: object) -> None:
        raise OSError(TOKEN)

    monkeypatch.setattr(groups, "write_json", fail)
    sent = platform.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "private-answer-marker"}),
                            Scope("group", "telegram", GROUP))
    assert not sent.error and "telegram_group_sent_save_failed" in caplog.text
    assert TOKEN not in caplog.text and "private-answer-marker" not in caplog.text


def test_completion_write_failure_leaves_mentions_unseen_for_retry(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]))
    open_group(platform)
    original = platform.groups.path.read_bytes()

    def fail(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", fail)
        with pytest.raises(OSError):
            platform.conversation_done(Scope("group", "telegram", GROUP))
        assert platform.group_listing()[0]["mentions"] == 1
        assert platform.groups.path.read_bytes() == original
    platform.conversation_done(Scope("group", "telegram", GROUP))
    assert not platform.group_listing()


def test_group_stop_does_not_stop_other_groups_or_private_replies(tmp_path: Path, runtime: RuntimeFactory) -> None:
    transport = GroupTransport([[update(1, item=group_message()), update(2, item=group_message(2, group=OTHER_GROUP))]])
    platform = group_adapter(tmp_path / "runtime", transport, configured=[GROUP, OTHER_GROUP])
    open_group(platform)
    open_group(platform, identity=OTHER_GROUP)
    run = runtime(adapters={"telegram": platform})
    transport.queue("sendMessage", response({"ok": False, "description": "CHAT_WRITE_FORBIDDEN"}, 400))
    scopes = [Scope("group", "telegram", GROUP), Scope("group", "telegram", OTHER_GROUP),
              Scope("dm", "telegram", PERSON, PERSON)]
    for scope in scopes:
        run.store.data["session_rounds"][scope.key] = "example-round"
    spec = next(tool for tool in platform.group_tools() if tool.writes)
    first = run.engine.sessions._platform(ToolCall("one", "telegram_group_reply", {"reply_to": "1", "text": "answer"}),
        scopes[0], platform, spec, [], NOW, Limits())
    assert first.error and run.engine.backoff.stopped("telegram", GROUP, NOW)
    assert not run.engine.backoff.stopped("telegram", OTHER_GROUP, NOW)
    assert not run.engine.backoff.stopped("telegram", PERSON, NOW)
    second = run.engine.sessions._platform(ToolCall("two", "telegram_group_reply", {"reply_to": "2", "text": "answer"}),
        scopes[1], platform, spec, [], NOW, Limits())
    dm_spec = next(tool for tool in platform.conversation_tools() if tool.writes)
    private = run.engine.sessions._platform(ToolCall("three", "telegram_dm_reply", {"text": "answer"}),
        scopes[2], platform, dm_spec, [], NOW, Limits())
    assert not second.error and not private.error


def test_second_group_open_replaces_selection_and_clears_previous_note(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    transport = GroupTransport([[update(i, item=group_message(i)) for i in range(1, 4)]])
    platform = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[
        reply("telegram_group_open", group=GROUP, count=0, mentions=3, before=0, after=0, note="old-note-marker"),
        reply("telegram_group_open", group=GROUP, count=0, mentions=1, before=0, after=0), ChatResult(), ChatResult()])
    run.engine.run(NOW)
    group_prompt = starts(run)[-1]
    assert "[3]" in group_prompt and "[1]" not in group_prompt and "[2]" not in group_prompt
    assert "old-note-marker" not in group_prompt
    assert platform.group_listing()[0]["mentions"] == 2


def test_open_and_read_fetch_failures_use_collected_context_without_logging_content(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = GroupTransport([[update(i, item=group_message(i, mention=i == 2)) for i in range(1, 4)]])
    platform = group_adapter(tmp_path, transport)
    platform.collect(NOW)
    transport.queue("getUpdates", TransportError(TOKEN), TransportError(TOKEN))
    assert [event.raw["label"] for event in open_group(platform, count=0, before=0, after=0)] == ["2"]
    result = platform.execute(ToolCall("read", "telegram_group_read", {"message": "2", "before": 1, "after": 1}),
                              Scope("group", "telegram", GROUP))
    assert [event.raw["label"] for event in result.events] == ["1", "3"]
    assert "group_open_fetch_failed" in caplog.text and "group_read_fetch_failed" in caplog.text
    assert TOKEN not in caplog.text and "group-body-marker" not in caplog.text


def test_heartbeat_full_group_and_private_flow_read_image_reply_and_no_body_leak(
        runtime: RuntimeFactory, config: InstanceConfig, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = GroupTransport([[update(1, item=group_message(1, mention=False)),
        update(2, item=group_message(2, photo=[{"file_id": "photo", "width": 2, "height": 3}])), update(3)]])
    platform = group_adapter(tmp_path / "runtime", transport)
    run = runtime(settings=replace(config, owner={"telegram": OWNER}), adapters={"telegram": platform}, script=[
        reply("telegram_group_open", group=GROUP, count=0, before=0, after=0),
        reply("telegram_dm_open", conversation=PERSON), ChatResult(), ChatResult(),
        reply("telegram_group_read", message="2", before=1, after=1), reply("image_view", ref="x1"),
        reply("telegram_group_reply", reply_to="2", text="group answer"), ChatResult()])

    def before_model() -> None:
        if len(run.provider.calls) == 4:
            assert any(row["payload"].get("event_id") == GROUP + ":2" for row in records(run) if row["direction"] == "in")

    run.provider.before_chat = before_model
    limits = run.engine.run(NOW)
    assert limits.sessions == 3 and limits.sent == 1 and limits.main_completed
    prompts = starts(run)
    assert [prompt.split("Session: ")[1].splitlines()[0] for prompt in prompts] == [
        "main", f"dm:telegram:{PERSON}", f"group:telegram:{GROUP}"]
    assert "group-body-marker" not in prompts[0] and "private-body" not in prompts[0]
    assert "group-body-marker" in prompts[-1] and "[image x1]" in prompts[-1]
    group_calls = [messages for messages, _, _ in run.provider.calls if "Session: group:" in messages[1]["content"]]
    assert "group-context-1" in json.dumps(group_calls)
    assert any(call[1].endswith("getFile") for call in transport.calls)
    assert not platform.group_listing() and not platform.private_listing() and not run.store.data["pending"]
    assert "group-body-marker" not in run.store.path.read_text(encoding="utf-8")
    assert "group-body-marker" not in caplog.text and TOKEN not in caplog.text
    assert all("group-body-marker" not in text for path, text in run.backend.writes if path.startswith("public/"))
    assert any(path.startswith("groups/") for path in run.backend.contents)
    run.provider.before_chat = None
    next_round = run.engine.run(NOW + timedelta(minutes=10))
    assert next_round.sessions == 1 and not platform.group_listing()
    assert f"Group telegram:{GROUP}: processed, sent 1 messages" in starts(run)[-1]
    assert "group-body-marker" not in starts(run)[-1]


def test_only_shown_group_messages_are_archived_without_contact_or_state_bodies(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, mention=i == 2)) for i in range(1, 4)]])
    platform = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform}, script=[
        reply("telegram_group_open", group=GROUP, count=0, before=0, after=0), ChatResult(), ChatResult()])
    run.engine.run(NOW)
    incoming = [row for row in records(run) if row["direction"] == "in"]
    assert [row["payload"]["event_id"] for row in incoming] == [GROUP + ":2"]
    assert all("group-context-" not in text for text in run.backend.contents.values())
    assert len(platform.groups.data(NOW)["groups"][GROUP]["messages"]) == 3
    assert platform.data.get("contacts", {}) == {} and not run.store.data["pending"]
    assert "group-body-marker" not in json.dumps(run.store.data)


@pytest.mark.parametrize("failure", ["model", "budget"])
def test_interruption_keeps_mentions_and_own_reply_survives_restart_without_duplicate_send(
        tmp_path: Path, runtime: RuntimeFactory, config: InstanceConfig, failure: str) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path / "runtime", transport)
    script = [reply("telegram_group_open", group=GROUP), ChatResult(),
        reply("telegram_group_reply", reply_to="1", text="one answer"),
        ProviderError("rejected") if failure == "model" else replace(reply("do_nothing"), cost_usd=float(config.usd_per_month))]
    run = runtime(adapters={"telegram": platform}, script=script)
    first = run.engine.run(NOW)
    assert first.blocked and platform.group_listing()[0]["mentions"] == 1
    restarted_transport = GroupTransport()
    restarted_platform = group_adapter(run.data_dir, restarted_transport)
    restarted = runtime(adapters={"telegram": restarted_platform}, data_dir=run.data_dir, script=[
        reply("telegram_group_open", group=GROUP), ChatResult(),
        reply("telegram_group_reply", reply_to="1", text="one answer"), ChatResult()])
    restarted.engine.budget.limit += 20
    restarted.engine.run(NOW + timedelta(minutes=10))
    assert (
        'you: [replying to 1 by Example Person (@example_person): "@example_bot group-body-marker"]\n'
        '    one answer'
    ) in starts(restarted)[-1]
    assert not restarted_platform.group_listing()
    assert len([call for call in transport.calls if call[1].endswith("sendMessage")]) == 1
    assert not any("/send" in call[1] for call in restarted_transport.calls)


@pytest.mark.parametrize("failure", [TransportError(TOKEN), HttpResponse(200, {}, TOKEN.encode()),
    response({"ok": False, "description": TOKEN}, 503)])
def test_uncertain_group_send_is_cached_once_without_blocking_or_secret_leak(
        tmp_path: Path, runtime: RuntimeFactory, failure: Exception | HttpResponse) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path / "runtime", transport)
    open_group(platform)
    run = runtime(adapters={"telegram": platform})
    transport.queue("sendMessage", failure)
    scope = Scope("group", "telegram", GROUP)
    run.store.data["session_rounds"][scope.key] = "example-round"
    spec = next(tool for tool in platform.group_tools() if tool.writes)
    call = ToolCall("send", "telegram_group_reply", {"reply_to": "1", "text": "answer"})
    first = run.engine.sessions._platform(call, scope, platform, spec, [], NOW, Limits())
    second = run.engine.sessions._platform(call, scope, platform, spec, [], NOW, Limits())
    assert first.error and first.data["error"] == "result_unknown" and first.data == second.data
    assert not run.store.data["attempts"] and not run.engine.sessions.blocked_scope(scope)
    assert len([request for request in transport.calls if request[1].endswith("sendMessage")]) == 1
    assert TOKEN not in json.dumps(first.data) + json.dumps(run.store.data)
