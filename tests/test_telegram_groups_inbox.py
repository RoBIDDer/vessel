"""M16b configuration, durable collection, mention recognition and retention."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import logging
import os
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.groups import GROUP
from tests.fakes.telegram import PERSON, TOKEN, adapter, ok, settings, update
from tests.fakes.telegram_groups import BOT_ID, NEW_GROUP, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.fakes.transport import FakeTransport
from vessel.adapters.telegram import TelegramError, groups, inbox
from vessel.config import ConfigError, InstanceConfig
from vessel.core.prompt import system_prompt, user_prompt
from tests.fakes import m16_legacy
from vessel.http import TransportError
from vessel.types import Json, Scope, ToolCall


@pytest.mark.parametrize("value", [[], [GROUP], [GROUP, OTHER_GROUP], [f"-{i}" for i in range(1, 42)]])
def test_group_config_accepts_unique_negative_id_strings_without_count_limit(value: list[str]) -> None:
    assert settings(groups=value)["groups"] == value


@pytest.mark.parametrize("value", [None, GROUP, 1, [1], [True], ["0"], ["-0"], ["-01"], ["1"],
    ["-1\n"], [" -1"], ["-１"], ["--1"], [GROUP, GROUP], [[]]])
def test_invalid_group_config(value: object) -> None:
    with pytest.raises(ConfigError):
        settings(groups=value)


@pytest.mark.parametrize("explicit_empty", [False, True])
def test_without_groups_requests_tools_and_prompts_remain_identical(
        tmp_path: Path, runtime: RuntimeFactory, config: InstanceConfig, explicit_empty: bool) -> None:
    transport = GroupTransport([[update()]])
    platform = group_adapter(tmp_path / "runtime", transport, configured=[])
    if not explicit_empty:
        platform = adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": platform})
    platform.collect(NOW)
    assert [call[1].rsplit("/", 1)[1] for call in transport.calls] == ["getUpdates", "getUpdates"]
    assert transport.calls[0][3] == b'{"timeout": 0, "limit": 100, "allowed_updates": ["message"], "offset": 0}'
    assert not platform.group_tools() and not run.engine.sessions.group_adapters()
    plain = adapter(tmp_path / "plain", FakeTransport([]))
    assert platform.public_tools() == plain.public_tools() and platform.conversation_tools() == plain.conversation_tools()
    assert "groups" not in settings()
    for scope in (Scope("main"), Scope("dm", "telegram", PERSON, PERSON)):
        assert run.engine.sessions.tools(scope) == m16_legacy.legacy_tools(run.engine.sessions, scope)
        assert system_prompt({}, scope, config) == m16_legacy.with_wake_choice(m16_legacy.system_prompt({}, scope, config))
        args = (scope, NOW, config.zone, run.engine.budget.view(NOW), {}, [], [], [], [], [])
        assert user_prompt(*args, config=config) == m16_legacy.user_prompt(*args, config=config)


@pytest.mark.parametrize("failure", [None, "group", "groups", "inbox"])
def test_mixed_page_saves_groups_before_offset_and_never_confirms_a_failed_write(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None) -> None:
    transport = GroupTransport([[update(1), update(2, item=group_message(2)), update(3, item=group_message(2))]])
    platform = group_adapter(tmp_path, transport)
    writes: list[str] = []
    original = inbox.write_json

    def save(path: Path, value: Json) -> None:
        name = "groups" if path.name == "telegram_groups.json" else "inbox" if path.name == "telegram_inbox.json" else "group"
        writes.append(name)
        if name == failure:
            raise OSError("disk full")
        original(path, value)

    def before(name: str, encoded: bytes | None) -> None:
        if name == "getUpdates" and encoded and json.loads(encoded)["offset"]:
            assert json.loads(platform.path.read_text(encoding="utf-8"))["offset"] == 4
            group_data = json.loads(platform.groups.group_path(GROUP).read_text(encoding="utf-8"))
            assert len(group_data["messages"]) == 1

    transport.before_request = before
    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", save)
        patch.setattr(inbox, "write_json", save)
        if failure:
            with pytest.raises(OSError):
                platform.collect(NOW)
            assert len(transport.calls) == 2 and platform.mailbox["offset"] == 0
            assert writes == ["group", "groups", "inbox"][:["group", "groups", "inbox"].index(failure) + 1]
        else:
            platform.collect(NOW)
            assert writes == ["group", "groups", "inbox", "inbox"]
            assert platform.private_listing()[0]["unread_count"] == 1
            assert set(platform.data["contacts"]) == {PERSON}
    restarted = group_adapter(tmp_path, GroupTransport([[update(1), update(2, item=group_message(2))]]))
    restarted.collect(NOW)
    assert len(restarted.groups.data(NOW)["groups"][GROUP]["messages"]) == 1
    assert restarted.private_listing()[0]["unread_count"] == 1
    assert "group-body-marker" not in json.dumps(restarted.data)
    if os.name != "nt":
        assert restarted.groups.path.stat().st_mode & 0o777 == 0o600


def test_unconfigured_groups_keep_only_names_bounded_and_throttled(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, group=f"-{100 + i}",
        chat={"id": -(100 + i), "type": "group", "title": f"Club {i}\n\x00"})) for i in range(1, 23)]])
    platform = group_adapter(tmp_path, transport, configured=[])
    platform.collect(NOW)
    data = platform.groups.data(NOW)
    assert len(data["seen"]) == 20 and not data["groups"]
    assert "group-body-marker" not in platform.groups.path.read_text(encoding="utf-8")
    assert all("\n" not in item["name"] and "\x00" not in item["name"] for item in data["seen"].values())
    assert all(call[1].endswith("getUpdates") for call in transport.calls)
    writes: list[Json] = []
    original = groups.write_json
    monkeypatch.setattr(groups, "write_json", lambda path, value: (writes.append(deepcopy(value)), original(path, value)))
    retained_id = next(iter(data["seen"]))
    item = group_message(group=retained_id, chat={"id": int(retained_id), "type": "group", "title": data["seen"][retained_id]["name"]})
    transport.pages.append([update(30, item=item)])
    platform.collect(NOW)
    assert not writes
    platform.clock = lambda: NOW + timedelta(hours=1, seconds=1)
    transport.pages.append([update(31, item=item)])
    platform.collect(NOW)
    assert len(writes) == 1 and writes[0]["seen"][retained_id]["at"] != data["seen"][retained_id]["at"]


@pytest.mark.parametrize("content", ["{broken", "[]", '{"groups":{},"seen":{},"aliases":[]}',
    '{"groups":{"-1":{"messages":[{}]}},"seen":{},"aliases":{}}'])
def test_corrupt_group_file_is_quarantined_and_readonly_check_preserves_it(tmp_path: Path, content: str) -> None:
    path = tmp_path / "telegram_groups.json"
    path.write_text(content, encoding="utf-8")
    assert groups.load(path, NOW, dry_run=True, readonly=True) == groups.empty()
    assert not list(tmp_path.glob("telegram_groups.bad-*")) and path.read_text(encoding="utf-8") == content
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]))
    platform.collect(NOW)
    quarantined = list(tmp_path.glob("telegram_groups.bad-*"))
    assert len(quarantined) == 1 and quarantined[0].read_text(encoding="utf-8") == content
    assert platform.group_listing()[0]["mentions"] == 1


def test_retention_counts_only_unseen_mentions_and_expires_on_empty_fetch(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(groups, "MAX_MESSAGES", 3)
    transport = GroupTransport([[update(i, item=group_message(i, mention=i != 2)) for i in range(1, 6)]])
    platform = group_adapter(tmp_path, transport)
    platform.collect(NOW)
    data = platform.groups.data(NOW)["groups"][GROUP]
    assert [item["message_id"] for item in data["messages"]] == [3, 4, 5]
    assert data["dropped"] == 1
    data["messages"][0]["seen"] = True
    platform.clock = lambda: NOW + timedelta(days=8)
    platform.collect(NOW)
    data = platform.groups.data(NOW)["groups"][GROUP]
    assert data["messages"] == [] and data["dropped"] == 3
    assert not platform.group_listing()


@pytest.mark.parametrize("expiry", [False, True])
def test_replaying_trimmed_page_after_inbox_failure_does_not_count_dropped_mentions_twice(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expiry: bool) -> None:
    monkeypatch.setattr(groups, "MAX_MESSAGES", 1)
    page = [update(i, item=group_message(i, date=int((NOW - timedelta(days=8) if expiry else NOW).timestamp())))
            for i in range(1, 4)]
    platform = group_adapter(tmp_path, GroupTransport([page]))

    def fail(*args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(inbox, "write_json", fail)
        with pytest.raises(OSError):
            platform.collect(NOW)
    expected = 3 if expiry else 2
    assert platform.groups.data(NOW)["groups"][GROUP]["dropped"] == expected
    restarted = group_adapter(tmp_path, GroupTransport([page]))
    restarted.collect(NOW)
    assert restarted.groups.data(NOW)["groups"][GROUP]["dropped"] == expected


def test_real_retention_constants_and_cutoff_boundary() -> None:
    assert groups.MAX_MESSAGES == 3000 and groups.MAX_AGE == timedelta(days=7) and groups.MAX_SEEN == 20
    store = groups.GroupStore(Path("unused"), [GROUP])
    data = groups.empty()
    for number, age in ((1, timedelta(days=7)), (2, timedelta(days=7, seconds=1))):
        store.receive(data, group_message(number, date=int((NOW - age).timestamp())), NOW, BOT_ID, "example_bot")
    groups.trim(data, NOW)
    assert [item["message_id"] for item in data["groups"][GROUP]["messages"]] == [1]
    assert data["groups"][GROUP]["dropped"] == 1


def test_dry_run_does_not_request_quarantine_or_save(tmp_path: Path, runtime: RuntimeFactory) -> None:
    directory = tmp_path / "runtime"
    directory.mkdir()
    path = directory / "telegram_groups.json"
    path.write_text("corrupt", encoding="utf-8")
    transport = GroupTransport()
    platform = group_adapter(directory, transport)
    run = runtime(adapters={"telegram": platform}, data_dir=directory, dry_run=True)
    run.engine.collect(NOW)
    platform.poll({"data": {}})
    assert platform.group_listing() == []
    platform.conversation_done(Scope("group", "telegram", GROUP))
    assert not transport.calls and path.read_text(encoding="utf-8") == "corrupt"
    assert not list(directory.glob("telegram_groups.bad-*"))


def test_dry_run_can_inspect_collected_mentions_without_marking_or_sending(tmp_path: Path) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]))
    platform.collect(NOW)
    before = platform.groups.path.read_bytes()
    transport = GroupTransport()
    simulated = group_adapter(tmp_path, transport)
    simulated.dry_run = True
    scope = Scope("group", "telegram", GROUP)
    opened = simulated.execute(ToolCall("open", "telegram_group_open", {"group": GROUP}), Scope("main"))
    assert not opened.error and len(simulated.group_messages(scope)) == 1
    assert simulated.execute(ToolCall("send", "telegram_group_reply", {"reply_to": "1", "text": "answer"}), scope).data == {"dry_run": True}
    assert simulated.execute(ToolCall("post", "telegram_group_reply", {"images": ["d1"]}), scope).data == {"dry_run": True}
    simulated.conversation_done(scope)
    assert not transport.calls and simulated.groups.path.read_bytes() == before
    assert simulated.group_listing()[0]["mentions"] == 1


def test_invalid_group_messages_and_system_messages_do_not_log_content_or_affect_private_inbox(
        tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    bad = group_message(date="group-body-marker " + TOKEN)
    service = group_message()
    service.pop("text")
    service["new_chat_members"] = []
    platform = group_adapter(tmp_path, GroupTransport([[update(1, item=bad), update(2, item=service),
        update(3, item=group_message(3, **{"from": {"id": 3000003, "is_bot": True}}))]]))
    platform.collect(NOW)
    assert not platform.private_listing() and not platform.group_listing()
    assert GROUP not in platform.groups.data(NOW)["groups"]
    assert "group-body-marker" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.parametrize("identity", [None, {}, {"id": True, "username": "example_bot"},
    {"id": 2000000, "username": TOKEN}, TransportError(TOKEN)])
def test_get_me_failure_is_fetch_failure_without_ack_or_token_leak(tmp_path: Path, identity: object) -> None:
    transport = GroupTransport()
    transport.queue("getMe", identity if isinstance(identity, Exception) else ok(identity))
    platform = group_adapter(tmp_path, transport)
    with pytest.raises(TelegramError) as caught:
        platform.collect(NOW)
    assert len(transport.calls) == 1 and not platform.path.exists() and not platform.groups.path.exists()
    assert TOKEN not in str(caught.value) + caught.value.says
    platform.collect(NOW)
    platform.collect(NOW)
    assert len([call for call in transport.calls if call[1].endswith("getMe")]) == 2


def test_bot_identity_is_cached_for_process_and_refetched_after_restart(tmp_path: Path) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path, transport)
    platform.collect(NOW)
    platform.collect(NOW)
    assert len([call for call in transport.calls if call[1].endswith("getMe")]) == 1
    restarted_transport = GroupTransport()
    restarted = group_adapter(tmp_path, restarted_transport)
    assert restarted.group_listing()[0]["mentions"] == 1 and not restarted_transport.calls
    restarted.collect(NOW)
    assert restarted_transport.calls[0][1].endswith("getMe")


@pytest.mark.parametrize("text,entities,expected", [
    ("@example_bot", [{"type": "mention", "offset": 0, "length": 12}], True),
    ("@EXAMPLE_BOT", [{"type": "mention", "offset": 0, "length": 12}], True),
    ("😀 @example_bot", [{"type": "mention", "offset": 3, "length": 12}], True),
    ("😀 @example_bot", [{"type": "mention", "offset": 2, "length": 12}], False),
    ("@example_bot_extra", [{"type": "mention", "offset": 0, "length": 18}], False),
    ("mail@example_bot", [{"type": "email", "offset": 0, "length": 16}], False),
    ("/start@EXAMPLE_BOT", [{"type": "bot_command", "offset": 0, "length": 18}], True),
    ("/start@other_bot", [{"type": "bot_command", "offset": 0, "length": 16}], False),
    ("Example", [{"type": "text_mention", "offset": 0, "length": 7, "user": {"id": int(BOT_ID)}}], True),
    ("Example", [{"type": "text_mention", "offset": 0, "length": 7, "user": {"id": int(PERSON)}}], False),
    ("@example_bot", [], False),
    ("@example_bot", [{"type": "mention", "offset": -1, "length": 12}], False),
    ("@example_bot", [{"type": "mention", "offset": True, "length": 12}], False),
])
@pytest.mark.parametrize("caption", [False, True])
def test_entity_mentions_use_utf16_exact_identity_and_caption(
        text: str, entities: list[Json], expected: bool, caption: bool) -> None:
    item = {"caption" if caption else "text": text, "caption_entities" if caption else "entities": entities}
    assert groups.mentions(item, BOT_ID, "example_bot") == expected


@pytest.mark.parametrize("forward,reply_id,topic,expected", [
    (False, BOT_ID, False, True), (True, BOT_ID, False, True), (False, PERSON, False, False),
    (False, BOT_ID, True, False), (True, None, False, False)])
def test_forwarded_entities_are_ignored_but_real_replies_still_count(
        forward: bool, reply_id: str | None, topic: bool, expected: bool) -> None:
    item = group_message(mention=reply_id is None)
    if forward:
        item["forward_origin"] = {"type": "user"}
    if reply_id is not None:
        item["reply_to_message"] = {"message_id": 9, "from": {"id": int(reply_id)},
                                    **({"forum_topic_created": {}} if topic else {})}
    assert groups.mentions(item, BOT_ID, "example_bot") == expected


@pytest.mark.parametrize("sender", ["human", "anonymous", "channel", "bot"])
def test_group_author_identity_reply_excerpt_and_media(sender: str) -> None:
    item = group_message(2, mention=False, photo=[{"file_id": "small", "width": 1, "height": 1},
        {"file_id": "large", "width": 2, "height": 3}], reply_to_message={"message_id": 1,
        "text": "line\n" + "x" * 200, "from": {"id": int(BOT_ID)}}, message_thread_id=7)
    if sender in {"anonymous", "channel"}:
        item["sender_chat"] = {"id": -3000003, "title": "Example channel\x00"}
        item["from"] = {"id": 3000004, "is_bot": True}
    elif sender == "bot":
        item["from"]["is_bot"] = True
    record = groups.convert(item, BOT_ID, "example_bot")
    if sender == "bot":
        assert record is None
        return
    assert record["author_id"] == (PERSON if sender == "human" else "3000003")
    if sender != "human":
        assert record["name"] == "Example channel (anonymous)"
    assert record["file_id"] == "large" and record["mention"] and record["thread_id"] is None
    assert record["text"].startswith('[replying to your message 1: "line ' + "x" * 95 + '"]\n')
    item["reply_to_message"]["from"]["id"] = int(PERSON)
    assert groups.convert(item, BOT_ID, "example_bot")["text"].startswith('[replying to 1: "')
    item["reply_to_message"]["forum_topic_created"] = {}
    assert not groups.convert(item, BOT_ID, "example_bot")["text"].startswith("[replying")


@pytest.mark.parametrize("field", ["new_chat_members", "left_chat_member", "pinned_message", "new_chat_title",
    "forum_topic_created", "forum_topic_closed", "delete_chat_photo", "group_chat_created"])
def test_service_messages_without_displayable_content_are_discarded(field: str) -> None:
    item = group_message()
    item.pop("text")
    item[field] = {}
    assert groups.convert(item, BOT_ID, "example_bot") is None


@pytest.mark.parametrize("configured,canonical", [
    ([NEW_GROUP], NEW_GROUP), ([GROUP, NEW_GROUP], NEW_GROUP), ([GROUP], GROUP),
])
def test_configured_group_id_takes_precedence_over_in_memory_migration_alias(
        tmp_path: Path, configured: list[str], canonical: str) -> None:
    path = tmp_path / "telegram_groups.json"
    data = groups.empty()
    groups.GroupStore(path, [GROUP]).migrate(data, GROUP, NEW_GROUP)
    store = groups.GroupStore(path, configured)
    assert data["aliases"][NEW_GROUP] == GROUP
    assert store.canonical(NEW_GROUP, data) == canonical
    assert store.canonical(OTHER_GROUP, data) is None
    store.receive(data, group_message(10, group=NEW_GROUP), NOW, BOT_ID, "example_bot")
    assert [item["message_id"] for item in data["groups"][canonical]["messages"]] == [10]
    assert data["groups"][canonical]["chat_id"] == NEW_GROUP
    assert not data["seen"]
    if canonical == NEW_GROUP:
        assert not data["groups"][GROUP]["messages"]


@pytest.mark.parametrize("direction", ["to", "from", "both"])
def test_supergroup_migration_is_durable_idempotent_and_keeps_canonical_conversation(
        tmp_path: Path, direction: str) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path, transport)
    platform.collect(NOW)
    migration = []
    if direction in {"to", "both"}:
        migration.append(update(2, item=group_message(2, migrate_to_chat_id=int(NEW_GROUP))))
    if direction in {"from", "both"}:
        migration.append(update(3, item=group_message(3, group=NEW_GROUP, migrate_from_chat_id=int(GROUP))))
    migration.append(update(4, item=group_message(1, group=NEW_GROUP)))
    transport.pages.append(migration)
    platform.collect(NOW)
    data = platform.groups.data(NOW)
    assert data["aliases"][NEW_GROUP] == GROUP and data["groups"][GROUP]["dropped"] == 1
    assert len(data["groups"][GROUP]["messages"]) == 1 and data["groups"][GROUP]["chat_id"] == NEW_GROUP
    restarted = group_adapter(tmp_path, GroupTransport())
    opened = restarted.execute(ToolCall("open", "telegram_group_open", {"group": GROUP}), Scope("main"))
    assert opened.opened[0].conversation_id == GROUP and not opened.events
    events = restarted.group_messages(Scope("group", "telegram", GROUP))
    assert events[0].conversation_id == GROUP and events[0].event_id == NEW_GROUP + ":1"
