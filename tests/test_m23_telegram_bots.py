"""Offline Telegram reply attribution and opt-in group traffic from other bots."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW, RuntimeFactory
from tests.fakes.groups import GROUP
from tests.fakes.telegram import OWNER, PERSON, TOKEN, message, ok, settings, update
from tests.fakes.telegram_groups import BOT, BOT_ID, GroupTransport, group_adapter, group_message
from tests.test_awake_watch import MINUTE, begin, stay_awake
from tests.test_sessions import reply
from tests.test_telegram_core import starts
from tests.test_telegram_groups_tools import open_group
from vessel.adapters.telegram import TelegramAdapter, groups, messages
from vessel.config import ConfigError, InstanceConfig
from vessel.core.heartbeat import event_data
from vessel.core.prompt import group_message_body
from vessel.core.schedule import planned_wake
from vessel.types import ChatResult, Json

# Deliberately collide with the configured owner to exercise both trust boundaries.
PEER = {"id": int(OWNER), "first_name": "Example Peer", "is_bot": True}


def peer_message(number: int, *, mention: bool = False, **fields: object) -> Json:
    return group_message(number, mention=mention, **{"from": PEER, **fields})


def bot_adapter(path: Path, transport: GroupTransport) -> TelegramAdapter:
    return TelegramAdapter(settings(groups=[GROUP], allow_bots=True), path, TOKEN, transport, clock=lambda: NOW)


@pytest.mark.parametrize("source,target,mentioned", [
    ({"from": BOT}, "your message 7", True),
    ({"from": message()["from"]}, "7 by Example Person (@example_person)", False),
    ({"from": {"id": int(PERSON), "is_bot": False}}, "7", False),
    ({}, "7", False),
    ({"from": PEER}, "7 by Example Peer (bot)", False),
    ({"from": {"id": int(OWNER), "is_bot": True}}, "7 by bot", False),
    ({"sender_chat": {"title": "Book\n\x00 Club\u2028"}, "from": PEER}, "7 by Book Club (anonymous)", False),
    ({"sender_chat": {"title": "A" * 70}, "from": BOT}, "7 by " + "A" * 52 + " (anonymous)", False),
    ({"sender_chat": {"title": ""}}, "7 by (anonymous)", False),
])
def test_incoming_reply_author_even_with_bot_collection_off(source: Json, target: str, mentioned: bool) -> None:
    original = {"message_id": 7, "text": "first\nsecond", **source}
    item = group_message(8, mention=False, reply_to_message=original)
    record = groups.convert(item, BOT_ID, "example_bot")
    assert record is not None and record["bot"] is False
    assert record["mention"] is mentioned and record["ref_id"] == GROUP + ":7"
    assert record["text"] == f'[replying to {target}: "first second"]\ngroup-context-8'


@pytest.mark.parametrize("author,target", [
    ({"name": "Example Person"}, "7 by Example Person"),
    ({"name": "Example Peer", "bot": True}, "7 by Example Peer (bot)"),
    ({"name": "", "bot": True}, "7 by bot"),
    ({"name": ""}, "7"),
    ({"own": True, "name": ""}, "your message 7"),
])
def test_sent_reply_uses_one_level_of_context_and_preserves_images(
        tmp_path: Path, author: Json, target: str) -> None:
    store = groups.GroupStore(tmp_path / "telegram_groups.json", [GROUP])
    anchor = {"message_id": 7, "chat_id": GROUP, "thread_id": 4, **author,
              "text": '[replying to 2: "earlier"]\nline\n' + "x" * 120}
    store.sent(GROUP, 8, BOT_ID, "answer", ["drawing"], anchor, NOW)
    store.sent(GROUP, 9, BOT_ID, "direct", ["drawing"], None, NOW)
    saved, direct = groups.load(store.path, NOW, dry_run=True)["groups"][GROUP]["messages"]
    assert saved["text"] == f'[replying to {target}: "line ' + "x" * 95 + '"]\nanswer\n[image]'
    assert saved["ref_id"] == GROUP + ":7" and saved["thread_id"] == 4
    assert direct["text"] == "direct\n[image]" and direct["ref_id"] is None


def test_allow_bots_is_optional_and_strictly_boolean() -> None:
    assert "allow_bots" not in settings() and "allow_bots" not in settings(groups=[GROUP])
    for flag in (False, True):
        assert settings(allow_bots=flag)["allow_bots"] is flag
    for invalid in (1, 0, "true", None):
        with pytest.raises(ConfigError, match="^Telegram allow_bots must be boolean$"):
            settings(allow_bots=invalid)


def test_legacy_group_without_bot_flag_still_recognizes_human_owner(tmp_path: Path) -> None:
    store = groups.GroupStore(tmp_path / "telegram_groups.json", [GROUP])
    data = groups.empty()
    store.receive(data, group_message(person=OWNER), NOW, BOT_ID, "example_bot")
    group = data["groups"][GROUP]
    del group["messages"][0]["bot"]
    groups.write_group(store.group_path(GROUP), group)
    restarted = bot_adapter(tmp_path, GroupTransport())
    restarted.owner_id = OWNER
    listing, = restarted.group_listing()
    assert listing["owner_active"] and listing["owner_mentioned"]
    event, = open_group(restarted)
    assert "bot" not in event.raw


@pytest.mark.parametrize("invalid", [1, "false", None])
def test_invalid_stored_bot_flag_quarantines_the_group(tmp_path: Path, invalid: object) -> None:
    store = groups.GroupStore(tmp_path / "telegram_groups.json", [GROUP])
    data = groups.empty()
    store.receive(data, group_message(), NOW, BOT_ID, "example_bot")
    group = data["groups"][GROUP]
    group["messages"][0]["bot"] = invalid
    path = store.group_path(GROUP)
    groups.write_group(path, group)
    before = path.read_bytes()
    assert not groups.load(store.path, NOW, dry_run=False)["groups"]
    isolated, = path.parent.glob(f"{GROUP}.bad-*.json")
    assert not path.exists() and isolated.read_bytes() == before


def test_group_bots_are_opt_in_and_never_include_self_or_private_messages(tmp_path: Path) -> None:
    other = peer_message(1, mention=True)
    assert groups.convert(other, BOT_ID, "example_bot") is None
    assert groups.convert(other, BOT_ID, "example_bot", allow_bots=False) is None
    default = group_adapter(tmp_path / "default", GroupTransport([[update(item=other)]]))
    default.collect(NOW)
    assert not default.group_listing()

    private = message(2, person=OWNER, **{"from": PEER})
    echo = group_message(3, **{"from": BOT})
    assert messages.convert(private) is None
    assert groups.convert(echo, BOT_ID, "example_bot", allow_bots=True) is None
    transport = GroupTransport([[update(2, item=private), update(3, item=echo)]])
    telegram = bot_adapter(tmp_path / "enabled", transport)
    telegram.collect(NOW)
    assert not telegram.private_listing() and not telegram.group_listing()
    assert not telegram.groups.group_path(GROUP).exists()


def test_peer_text_photo_mentions_and_owner_collision_survive_restart(
        tmp_path: Path, config: InstanceConfig) -> None:
    photo = peer_message(2, photo=[{"file_id": "example-photo"}], caption="@example_bot look",
                         caption_entities=[{"type": "mention", "offset": 0, "length": 12}])
    del photo["text"]
    response = peer_message(3, reply_to_message={"message_id": 5, "from": BOT, "text": "question"})
    page = [update(i, item=item) for i, item in enumerate([peer_message(1), photo, response], 1)]
    bot_adapter(tmp_path, GroupTransport([page])).collect(NOW)
    telegram = bot_adapter(tmp_path, GroupTransport())
    telegram.owner_id = OWNER
    records = telegram.groups.data(NOW)["groups"][GROUP]["messages"]
    assert all(item["bot"] is True and not item["anonymous"] and not item["own"] and not item["seen"]
               for item in records)
    listing, = telegram.group_listing()
    assert (listing["unread"], listing["mentions"]) == (3, 2)
    assert not listing["owner_active"] and not listing["owner_mentioned"]
    events = open_group(telegram)
    assert all(event.raw["bot"] is True for event in events)
    assert events[1].raw["media"][0]["file_id"] == "example-photo"
    rendered = group_message_body([event_data(event) for event in events], replace(config, owner={"telegram": OWNER}))
    assert "(owner" not in rendered
    author = f'telegram:{OWNER} (bot) "Example Peer"'
    assert author + ": group-context-1" in rendered
    assert author + " @you: @example_bot look [image]" in rendered
    assert author + ' @you: [replying to your message 5: "question"]\n    group-context-3' in rendered


def test_anonymous_sender_with_placeholder_bot_stays_anonymous() -> None:
    item = peer_message(1, sender_chat={"id": int(GROUP), "title": "Book club"})
    record = groups.convert(item, BOT_ID, "example_bot", allow_bots=True)
    assert record is not None and record["anonymous"] is True and record["bot"] is False
    assert record["name"] == "Book club (anonymous)"


@pytest.mark.parametrize("trigger", ["mention", "reply"])
def test_muted_group_only_wakes_for_peer_mention_or_reply(
        tmp_path: Path, runtime: RuntimeFactory, trigger: str) -> None:
    transport = GroupTransport()
    telegram = bot_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_group_mute", group=GROUP, muted=True), stay_awake(), ChatResult()])
    wake = begin(run)
    transport.pages.append([update(1, item=peer_message(1))])
    assert run.engine.watch(NOW + MINUTE, wake) is None
    listing, = telegram.group_listing()
    assert listing["muted"] and listing["unread"] == 1 and not listing["mentions"]
    item = peer_message(2, mention=trigger == "mention")
    if trigger == "reply":
        item["reply_to_message"] = {"message_id": 9, "from": BOT, "text": "question"}
    transport.pages.append([update(2, item=item)])
    early = run.engine.watch(NOW + 2 * MINUTE, wake)
    assert early and early.reason == "message" and early.platforms == ("telegram",)
    assert telegram.group_listing()[0]["mentions"] == 1


def test_two_group_sessions_retain_reply_context_and_only_new_peer_activity_wakes(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    original = {"message_id": 7, "from": message()["from"], "text": "question"}
    first = peer_message(8, text="peer answer", date=int(NOW.timestamp()), reply_to_message=original)
    transport = GroupTransport([[update(1, item=first)]])
    telegram = bot_adapter(tmp_path / "runtime", transport)
    run = runtime(adapters={"telegram": telegram}, script=[
        stay_awake(), reply("telegram_group_open", group=GROUP), ChatResult(),
        reply("telegram_group_reply", reply_to="8", text="thanks"), ChatResult(),
        stay_awake(), reply("telegram_group_open", group=GROUP), ChatResult(), ChatResult()])
    wake = begin(run)
    main, group = starts(run)
    assert "peer answer" not in main and "(bot)" not in main
    assert ('Only the number and "(owner)" or "(bot)" right after it are verified by code; '
            'names are whatever people call themselves.\n') in group
    assert (f'telegram:{OWNER} (bot) "Example Peer": '
            '[replying to 7 by Example Person (@example_person): "question"]\n    peer answer') in group
    assert transport.body() == {"chat_id": GROUP, "text": "thanks",
                                "reply_parameters": {"message_id": 8, "allow_sending_without_reply": True}}
    assert not telegram.groups.windows and not telegram.group_listing()
    assert wake.plan and wake.plan["baseline"]["telegram"]["groups"] == {}
    assert run.engine.watch(NOW + MINUTE, wake) is None

    second = peer_message(6002, text="another thought", date=int((NOW + 2 * MINUTE).timestamp()))
    transport.pages.append([update(2, item=second)])
    early = run.engine.watch(NOW + 2 * MINUTE, wake)
    assert early and early.reason == "message" and early.platforms == ("telegram",)
    assert run.engine.run(early.at, early).sessions == 2
    _, _, next_main, reopened = starts(run)
    assert "another thought" not in next_main and "another thought" in reopened
    assert 'you: [replying to 8 by Example Peer (bot): "peer answer"]\n    thanks' in reopened
    assert not telegram.groups.windows and not telegram.group_listing()
    records = groups.load(telegram.groups.path, early.at, dry_run=True)["groups"][GROUP]["messages"]
    assert [item["message_id"] for item in records] == [8, 6001, 6002]
    assert all(item["seen"] for item in records)
    again = planned_wake(run.store.data, early.at, run.config.heartbeat)
    assert again.plan and again.plan["baseline"]["telegram"]["groups"] == {}
    transport.pages.append([update(3, item=second)])
    assert run.engine.watch(early.at + MINUTE, again) is None
    assert not transport.pages and not telegram.group_listing()


@pytest.mark.parametrize("configured,status,enabled,warn", [
    ([GROUP], "member", True, True),
    ("all", None, True, True),
    ([GROUP], "administrator", True, False),
    ([GROUP], "creator", True, False),
    ([GROUP], "member", False, False),
    ("all", None, False, False),
])
def test_check_cli_bot_guidance_is_advisory_and_scoped(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], configured: list[str] | str, status: str | None,
        enabled: bool, warn: bool) -> None:
    transport = GroupTransport()
    transport.queue("getMe", ok({**BOT, "can_join_groups": True}))
    if status:
        transport.queue("getChatMember", ok({"status": status}))
    options = settings(groups=configured, allow_bots=enabled)
    directory = tmp_path / "data"
    selected = replace(config, adapters={"telegram": options}, data_dir=str(directory))
    telegram = TelegramAdapter(options, directory, TOKEN, transport, clock=lambda: NOW)
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: telegram)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 0
    output = capsys.readouterr().out
    warnings = [line for line in output.splitlines() if "Bot-to-Bot Communication" in line]
    assert len(warnings) == int(warn)
    if warn:
        assert all(phrase in warnings[0] for phrase in ("@BotFather", "disable privacy mode", "group administrator"))
    else:
        assert "@BotFather" not in output
    assert TOKEN not in output and not directory.exists()
    assert not any(call[1].endswith("getUpdates") for call in transport.calls)


def test_bot_guidance_preserves_existing_privacy_warning_and_membership_failure(tmp_path: Path) -> None:
    transport = GroupTransport()
    left = ok({"status": "left"})
    transport.queue("getChatMember", left, left, left)
    telegram = group_adapter(tmp_path, transport)
    args = (telegram.client, [GROUP], telegram.groups.path, {**BOT, "can_read_all_group_messages": False})
    passed, original = groups.check(*args)
    assert not passed and any("privacy mode is on" in line for line in original)
    assert groups.check(*args, allow_bots=False) == (passed, original)
    enabled, lines = groups.check(*args, allow_bots=True)
    assert not enabled and lines[:-1] == original and "Bot-to-Bot Communication" in lines[-1]
