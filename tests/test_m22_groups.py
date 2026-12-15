"""Offline Telegram discovery, unrestricted group windows and local notification settings."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.groups import GROUP
from tests.fakes.telegram import OWNER, PERSON, update
from tests.fakes.telegram_groups import NEW_GROUP, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.test_sessions import reply
from tests.test_telegram_core import starts
from tests.test_telegram_groups_tools import open_group
from tests.test_telegram_send import parts
from vessel.adapters.telegram import groups
from vessel.config import InstanceConfig
from vessel.core.state import StateStore
from vessel.types import ChatResult, Json, Scope, ToolCall


def test_group_tool_contracts_are_scoped_and_free(runtime: RuntimeFactory, tmp_path: Path) -> None:
    telegram = group_adapter(tmp_path / "runtime", GroupTransport())
    run = runtime(adapters={"telegram": telegram})

    def parameters(scope: Scope) -> dict[str, Json]:
        tools, _ = run.engine.sessions.tools(scope)
        return {tool.name: tool.parameters for tool in tools if tool.name.startswith("telegram_group_")}

    main = parameters(Scope("main"))
    assert set(main) == {"telegram_group_open", "telegram_group_list", "telegram_group_mute"}
    assert main["telegram_group_list"]["properties"] == {}
    assert main["telegram_group_mute"]["required"] == ["group", "muted"]
    assert main["telegram_group_mute"]["properties"]["muted"] == {"type": "boolean"}
    opening = main["telegram_group_open"]
    assert opening["required"] == ["group"]
    assert opening["properties"]["count"] == {"type": "integer", "minimum": 0, "maximum": 100, "default": 20}
    group = parameters(Scope("group", "telegram", GROUP))
    assert set(group) == {"telegram_group_read", "telegram_group_reply"}
    assert group["telegram_group_read"]["required"] == ["message", "before", "after"]
    assert set(group["telegram_group_reply"]["properties"]) == {"reply_to", "text", "images"}
    assert group["telegram_group_reply"]["required"] == []
    assert not parameters(Scope("dm", "telegram", PERSON, PERSON))
    for tool in telegram.public_tools() + telegram.group_tools():
        if tool.name.startswith("telegram_group_"):
            assert tool.price_usd == 0 and tool.writes == (tool.name == "telegram_group_reply")


def test_ordinary_messages_appear_in_main_but_only_selected_bodies_reach_group(
        runtime: RuntimeFactory, config: InstanceConfig, tmp_path: Path) -> None:
    page = [update(i, item=group_message(i, mention=False, person=OWNER)) for i in range(1, 4)]
    telegram = group_adapter(tmp_path / "runtime", GroupTransport([page]))
    run = runtime(settings=replace(config, owner={"telegram": OWNER}), adapters={"telegram": telegram}, script=[
        reply("telegram_group_list"), reply("telegram_group_open", group=GROUP, count=2), ChatResult(), ChatResult()])
    run.engine.run(NOW)
    main, group = starts(run)
    section = main.split("## Group chats\n")[1].split("\n\n")[0]
    assert f'group "Book club" · conversation {GROUP} · 3 new messages' in section
    assert "your owner sent a message" in section and "@you" not in section
    assert all("telegram_group_" + tool in section for tool in ("open", "list", "mute"))
    transcript = run.provider.calls[2][0]
    assert "group-context-" not in json.dumps(transcript)
    summary = json.loads(transcript[-1]["content"])["data"]
    assert summary == {"messages": 2, "unread_remaining": 1, "mentions": 0, "earlier_mentions": 0,
                       "muted": False, "message": "This group will be processed after this session ends"}
    assert "group-context-1" not in group and "group-context-2" in group and "group-context-3" in group
    restarted = group_adapter(run.data_dir, GroupTransport())
    remaining, = restarted.group_listing()
    assert remaining["unread"] == 1 and remaining["mentions"] == 0 and not remaining["muted"]
    assert [item["seen"] for item in restarted.groups.data(NOW)["groups"][GROUP]["messages"]] == [False, True, True]


def test_open_unions_latest_and_older_topic_context_without_duplicates(tmp_path: Path) -> None:
    page = [update(i, item=group_message(i, mention=i in {1, 4, 10}, thread=7 if i in {3, 4, 5} else 9))
            for i in range(1, 12)]
    telegram = group_adapter(tmp_path, GroupTransport([page]))
    opened = telegram.execute(ToolCall("open", "telegram_group_open", {
        "group": GROUP, "count": 3, "mentions": 2, "before": 1, "after": 1}), Scope("main"))
    assert not opened.events and "group-body-marker" not in json.dumps(opened.data)
    assert opened.data == {"messages": 6, "unread_remaining": 5, "mentions": 2, "earlier_mentions": 1,
                           "muted": False, "message": "This group will be processed after this session ends"}
    scope = Scope("group", "telegram", GROUP)
    assert [event.raw["label"] for event in telegram.group_messages(scope)] == ["3", "4", "5", "9", "10", "11"]
    telegram.conversation_done(scope)
    pending, = telegram.group_listing()
    assert (pending["unread"], pending["mentions"]) == (5, 1)
    assert pending["newest_at"] == (NOW + timedelta(seconds=8)).isoformat()
    assert pending["newest_mention_at"] == (NOW + timedelta(seconds=1)).isoformat()


@pytest.mark.parametrize("count", [None, 0, 100])
def test_open_recent_history_limits_for_ordinary_messages(tmp_path: Path, count: int | None) -> None:
    pages = [[update(i, item=group_message(i, mention=False)) for i in range(1, 101)],
             [update(101, item=group_message(101, mention=False))]]
    telegram = group_adapter(tmp_path, GroupTransport(pages))
    events = open_group(telegram, **({} if count is None else {"count": count}))
    expected = 20 if count is None else count
    assert [event.raw["label"] for event in events] == [str(i) for i in range(102 - expected, 102)]
    telegram.conversation_done(Scope("group", "telegram", GROUP))
    assert telegram.group_listing()[0]["unread"] == 101 - expected


def test_listing_owner_priority_then_notifications_then_latest_activity(tmp_path: Path) -> None:
    page = [update(i, item=group_message(i, group=f"-{i}", person=OWNER if i <= 2 else PERSON,
                                         mention=i in {1, 4})) for i in range(1, 7)]
    telegram = group_adapter(tmp_path, GroupTransport([page]), configured="all")
    telegram.owner_id = OWNER
    telegram.data["muted_groups"] = ["-1", "-2", "-4", "-6"]
    telegram.collect(NOW)
    listing = telegram.group_listing()
    assert [row["conversation"] for row in listing] == ["-1", "-2", "-5", "-4", "-3", "-6"]
    assert listing[0]["owner_mentioned"] and listing[0]["owner_active"]
    assert listing[1]["owner_active"] and not listing[1]["owner_mentioned"]
    assert all(not row["owner_active"] for row in listing[2:])
    assert listing[-1]["muted"] and not listing[-1]["mentions"]


def test_list_includes_read_and_uncached_groups_and_never_exposes_bodies(tmp_path: Path) -> None:
    transport = GroupTransport([[update(1, item=group_message(1, group=OTHER_GROUP)),
                                 update(2, item=group_message(2, mention=False))]])
    telegram = group_adapter(tmp_path, transport, configured=[NEW_GROUP, OTHER_GROUP, GROUP])
    open_group(telegram)
    scope = Scope("group", "telegram", GROUP)
    telegram.conversation_done(scope)
    main = Scope("main")
    telegram.execute(ToolCall("mute", "telegram_group_mute", {"group": OTHER_GROUP, "muted": True}), main)
    calls = len(transport.calls)
    result = telegram.execute(ToolCall("list", "telegram_group_list"), main)
    assert not result.error and not result.events and len(transport.calls) == calls
    assert result.data == {"total": 3, "groups": [
        {"conversation": GROUP, "title": "Book club", "muted": False, "unread": 0,
         "mentions": 0, "last_message_at": (NOW + timedelta(seconds=2)).isoformat()},
        {"conversation": OTHER_GROUP, "title": "Book club", "muted": True, "unread": 1,
         "mentions": 1, "last_message_at": (NOW + timedelta(seconds=1)).isoformat()},
        {"conversation": NEW_GROUP, "title": "", "muted": False, "unread": 0, "mentions": 0, "last_message_at": None}]}
    assert open_group(telegram)[0].text == "group-context-2"
    opened = telegram.execute(ToolCall("open", "telegram_group_open", {"group": OTHER_GROUP}), main)
    assert opened.data["muted"] and "group-body-marker" not in json.dumps(opened.data)


def test_done_does_not_rewrite_already_read_history_or_mark_unshown_messages(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = GroupTransport([[update(item=group_message(mention=False))]])
    telegram = group_adapter(tmp_path, transport)
    scope = Scope("group", "telegram", GROUP)
    telegram.execute(ToolCall("open", "telegram_group_open", {"group": GROUP}), Scope("main"))
    telegram.conversation_done(scope)
    assert telegram.group_listing()[0]["unread"] == 1
    open_group(telegram)
    telegram.conversation_done(scope)
    assert not telegram.group_listing()
    open_group(telegram)

    def unexpected_save(data: Json) -> None:
        pytest.fail("A read-only visit must not write the group store")

    monkeypatch.setattr(telegram.groups, "save", unexpected_save)
    telegram.conversation_done(scope)
    assert not telegram.groups.windows


def test_known_limit_counts_all_allowed_groups_and_main_truncates_at_thirty(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    page = [update(i, item=group_message(i, group=f"-{i}", mention=False)) for i in range(1, 54)]
    telegram = group_adapter(tmp_path / "runtime", GroupTransport([page]), configured="all", blocked=["-53"])
    run = runtime(adapters={"telegram": telegram})
    run.engine.run(NOW)
    main, = starts(run)
    assert main.count(" · 1 new message,") == 30 and "(22 more groups with new messages are not shown)" in main
    assert "conversation -52 " in main and "conversation -53 " not in main and "conversation -22 " not in main
    result = telegram.execute(ToolCall("list", "telegram_group_list"), Scope("main"))
    assert result.data["total"] == 52 and result.data["groups"] == telegram.groups.known(NOW)
    assert [item["conversation"] for item in result.data["groups"]] == [f"-{i}" for i in range(52, 2, -1)]


def test_first_post_to_configured_group_without_local_record(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = GroupTransport()
    telegram = group_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_group_open", group=GROUP, note="Say hello"), ChatResult(),
        reply("telegram_group_reply", text="First post"), ChatResult()])
    assert not telegram.groups.group_path(GROUP).exists()
    limits = run.engine.run(NOW)
    assert limits.sessions == 2 and limits.sent == 1
    main, group = starts(run)
    assert "## Group chats\nnone" in main and "First post" not in main
    assert "none (you opened this group yourself)" in group and "<<<\n>>>" not in group and "Say hello" in group
    assert transport.body() == {"chat_id": GROUP, "text": "First post"}
    stored = groups.load(telegram.groups.path, NOW, dry_run=True)["groups"][GROUP]
    own, = stored["messages"]
    assert stored["chat_id"] == GROUP and own["own"] and own["seen"] and own["text"] == "First post"
    assert own["ref_id"] is None and own["thread_id"] is None and not telegram.group_listing()
    assert telegram.groups.known(NOW)[0]["last_message_at"] == NOW.isoformat()
    assert open_group(telegram)[0].raw["own"]


def test_read_around_ordinary_message_and_reply_to_newly_shown_neighbor(tmp_path: Path) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, mention=False, thread=7 if i == 2 else 8))
                                 for i in range(1, 5)]])
    telegram = group_adapter(tmp_path, transport)
    scope = Scope("group", "telegram", GROUP)
    assert [event.raw["label"] for event in open_group(telegram, count=1)] == ["4"]
    for name, args in (("telegram_group_read", {"message": "3", "before": 1, "after": 1}),
                       ("telegram_group_reply", {"reply_to": "3", "text": "answer"})):
        error = telegram.execute(ToolCall("unseen", name, args), scope)
        assert error.error and error.data == "Message was not shown in this group session"
    transport.pages.append([update(5, item=group_message(5, mention=False, thread=8))])
    read = ToolCall("read", "telegram_group_read", {"message": "4", "before": 2, "after": 1})
    assert [event.raw["label"] for event in telegram.execute(read, scope).events] == ["1", "3", "5"]
    assert telegram.execute(read, scope).data["read"] == 0
    assert telegram.groups.message(GROUP, "2") is None
    result = telegram.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "3", "text": "answer"}), scope)
    assert not result.error and transport.body() == {"chat_id": GROUP, "text": "answer", "message_thread_id": 8,
        "reply_parameters": {"message_id": 3, "allow_sending_without_reply": True}}
    telegram.conversation_done(scope)
    stored = telegram.groups.data(NOW)["groups"][GROUP]["messages"]
    assert [item["message_id"] for item in stored if not item["seen"]] == [2]
    assert next(item for item in stored if item["own"])["ref_id"] == GROUP + ":3"
    assert telegram.group_listing()[0]["unread"] == 1


@pytest.mark.parametrize("args,method", [
    ({"text": "hello"}, "sendMessage"), ({"images": ["d1"]}, "sendPhoto"),
    ({"text": "hello", "images": ["d1", "d2"]}, "sendMediaGroup"),
])
def test_direct_group_posts_use_only_shared_topic_without_reply_parameters(
        tmp_path: Path, args: Json, method: str) -> None:
    transport = GroupTransport([[update(i, item=group_message(i, mention=False, thread=8)) for i in (1, 2)]])
    telegram = group_adapter(tmp_path, transport)
    open_group(telegram)
    sent = telegram.execute(ToolCall("post", "telegram_group_reply", args), Scope("group", "telegram", GROUP))
    assert not sent.error and transport.calls[-1][1].endswith("/" + method)
    if method == "sendMessage":
        assert transport.body() == {"chat_id": GROUP, "text": "hello", "message_thread_id": 8}
    else:
        fields = {item.get_param("name", header="content-disposition"): item.get_payload(decode=True)
                  for item in parts(transport)}
        assert "reply_parameters" not in fields and fields["message_thread_id"] == b"8"
        assert fields["chat_id"].decode() == GROUP
        if method == "sendPhoto":
            assert fields["caption"] == b"" and fields["photo"]
        else:
            assert json.loads(fields["media"])[0]["caption"] == "hello"
    own = next(item for item in telegram.groups.data(NOW)["groups"][GROUP]["messages"] if item["own"])
    assert own["ref_id"] is None and own["thread_id"] == 8


@pytest.mark.parametrize("other", [None, 9])
def test_mixed_topics_default_to_main_and_explicit_replies_follow_anchor(tmp_path: Path, other: int | None) -> None:
    transport = GroupTransport([[update(1, item=group_message(1, thread=8, mention=False)),
                                 update(2, item=group_message(2, thread=other, mention=False))]])
    telegram = group_adapter(tmp_path, transport)
    open_group(telegram)
    scope = Scope("group", "telegram", GROUP)
    assert not telegram.execute(ToolCall("post", "telegram_group_reply", {"text": "general"}), scope).error
    assert transport.body() == {"chat_id": GROUP, "text": "general"}
    assert not telegram.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "topic"}), scope).error
    assert transport.body()["message_thread_id"] == 8 and transport.body()["reply_parameters"]["message_id"] == 1


def test_post_cannot_choose_another_group_or_use_an_unopened_session(tmp_path: Path) -> None:
    transport = GroupTransport()
    telegram = group_adapter(tmp_path, transport, configured=[GROUP, OTHER_GROUP])
    assert open_group(telegram) == ()
    scope = Scope("group", "telegram", GROUP)
    for field in ("group", "chat_id", "conversation_id", "recipient_id", "message_thread_id"):
        call = ToolCall("bad", "telegram_group_reply", {"text": "hello", field: OTHER_GROUP})
        assert telegram.execute(call, scope).error
    for wrong in (Scope("main"), Scope("dm", "telegram", PERSON, PERSON),
                  Scope("group", "telegram", OTHER_GROUP), Scope("group", "x", GROUP)):
        assert telegram.execute(ToolCall("post", "telegram_group_reply", {"text": "hello"}), wrong).error
    assert not any("/send" in call[1] for call in transport.calls)


def test_mute_is_main_only_rejects_unknown_or_blocked_and_is_inert_in_dry_run(tmp_path: Path) -> None:
    transport = GroupTransport()
    telegram = group_adapter(tmp_path, transport, blocked=[OTHER_GROUP])
    main = Scope("main")
    mute = ToolCall("mute", "telegram_group_mute", {"group": GROUP, "muted": True})
    for scope in (Scope("dm", "telegram", PERSON, PERSON), Scope("group", "telegram", GROUP)):
        assert telegram.execute(mute, scope).error
        assert telegram.execute(ToolCall("list", "telegram_group_list"), scope).error
    for group in (NEW_GROUP, OTHER_GROUP):
        assert telegram.execute(ToolCall("mute", "telegram_group_mute", {"group": group, "muted": True}), main).error
    telegram.dry_run = True
    assert telegram.execute(mute, main).data == {"dry_run": True}
    assert not telegram.data and not transport.calls and not telegram.groups.path.exists()
    assert not telegram.execute(ToolCall("list", "telegram_group_list"), main).data["groups"][0]["muted"]


def test_mute_persists_canonical_ids_only_and_does_not_count_as_a_send(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    page = [update(1, item=group_message(migrate_to_chat_id=int(NEW_GROUP))),
            update(2, item=group_message(2, group=NEW_GROUP))]
    telegram = group_adapter(tmp_path / "runtime", GroupTransport([page]), configured=[GROUP, OTHER_GROUP])
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_group_mute", group=OTHER_GROUP, muted=True),
        reply("telegram_group_mute", group=GROUP, muted=True),
        reply("telegram_group_mute", group=GROUP, muted=True), ChatResult()])
    run.store.data["adapter_data"]["telegram"] = {"muted_groups": [OTHER_GROUP, OTHER_GROUP, 1, "bad", "-0", None]}
    assert run.engine.run(NOW).sent == 0
    saved = StateStore(run.data_dir).data["adapter_data"]["telegram"]
    assert saved["muted_groups"] == sorted([GROUP, OTHER_GROUP]) and NEW_GROUP not in saved["muted_groups"]
    assert not any("group-body-marker" in str(value) for value in saved.values())
    restarted = group_adapter(run.data_dir, GroupTransport(), configured=[GROUP, OTHER_GROUP])
    resumed = runtime(data_dir=run.data_dir, adapters={"telegram": restarted}, script=[
        reply("telegram_group_mute", group=GROUP, muted=False), ChatResult()])
    resumed.engine.run(NOW + timedelta(minutes=10))
    assert " · muted" in starts(resumed)[0] and "1 @you" in starts(resumed)[0]
    result = json.loads(resumed.provider.calls[1][0][-1]["content"])
    assert result["data"] == {"group": GROUP, "muted": False}
    assert not restarted.group_listing()[0]["muted"]
    assert StateStore(run.data_dir).data["adapter_data"]["telegram"]["muted_groups"] == [OTHER_GROUP]
