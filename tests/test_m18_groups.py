"""M18 unrestricted groups, isolated persistence and read-only diagnostics."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW, RuntimeFactory
from tests.fakes.groups import GROUP, GroupAdapter
from tests.fakes.telegram import OWNER, PERSON, TOKEN, ok, settings, update
from tests.fakes.telegram_groups import BOT, BOT_ID, NEW_GROUP, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.fakes.transport import response
from tests.test_sessions import reply
from tests.test_telegram_core import starts
from tests.test_telegram_groups_tools import open_group
from vessel.adapters.telegram import TelegramError, groups, inbox
from vessel.config import ConfigError, InstanceConfig
from vessel.core.prompt import user_prompt
from vessel.http import TransportError
from vessel.types import ChatResult, Json, Scope, ToolCall


def legacy(path: Path) -> Json:
    store = groups.GroupStore(path, [GROUP, OTHER_GROUP])
    data = groups.empty()
    for identity in (GROUP, OTHER_GROUP):
        store.receive(data, group_message(group=identity), NOW, BOT_ID, "example_bot")
        del data["groups"][identity]["recent"]
    data["aliases"][NEW_GROUP] = GROUP
    data["recent"] = [GROUP + ":1", OTHER_GROUP + ":1", NEW_GROUP + ":2"]
    groups.write_json(path, data)
    return data


def snapshot(directory: Path) -> dict[str, bytes]:
    return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


@pytest.mark.parametrize("configured", ["all", [], [GROUP]])
def test_configuration_accepts_all_and_unbounded_blocked_groups(configured: str | list[str]) -> None:
    blocked = [f"-{index}" for index in range(1, 42)]
    assert settings(groups=configured, blocked_groups=blocked)["blocked_groups"] == blocked
    assert settings(blocked_groups=[])["blocked_groups"] == []


@pytest.mark.parametrize("value", [None, True, 1, "all", GROUP, [1], [True], [None], [[]],
    ["0"], ["-0"], ["-01"], ["1"], ["-１"], ["-1\n"], [" -1"], [GROUP, GROUP]])
def test_invalid_blocked_group_configuration(value: object) -> None:
    with pytest.raises(ConfigError):
        settings(groups="all", blocked_groups=value)


@pytest.mark.parametrize("value", ["ALL", " all", "all\n", "none", "*", GROUP])
def test_only_exact_all_string_is_accepted(value: str) -> None:
    with pytest.raises(ConfigError):
        settings(groups=value)


def test_explicit_group_cannot_also_be_blocked() -> None:
    with pytest.raises(ConfigError, match="overlap"):
        settings(groups=[GROUP, OTHER_GROUP], blocked_groups=[OTHER_GROUP])


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_first_mention_in_unknown_group_can_be_listed_opened_read_and_replied(
        tmp_path: Path, chat_type: str) -> None:
    transport = GroupTransport([[update(item=group_message(chat={"id": int(GROUP), "type": chat_type, "title": "Club"}))]])
    platform = group_adapter(tmp_path, transport, configured="all")
    assert platform.groups.enabled and platform.group_tools()
    assert any(tool.name == "telegram_group_open" for tool in platform.public_tools())
    unknown = platform.execute(ToolCall("open", "telegram_group_open", {"group": GROUP}), Scope("main"))
    assert unknown.error and "Unknown Telegram group" in unknown.data and not transport.calls
    platform.collect(NOW)
    assert [item["conversation"] for item in platform.group_listing()] == [GROUP]
    assert platform.groups.allows(GROUP) and not platform.groups.allows(OTHER_GROUP)
    assert len(open_group(platform, before=0, after=0)) == 1
    scope = Scope("group", "telegram", GROUP)
    assert platform.execute(ToolCall("read", "telegram_group_read", {"message": "1", "before": 1, "after": 1}), scope).data["read"] == 0
    assert not platform.execute(ToolCall("send", "telegram_group_reply", {"reply_to": "1", "text": "answer"}), scope).error
    assert transport.body()["chat_id"] == GROUP
    platform.conversation_done(scope)
    assert not platform.group_listing() and not platform.groups.data(NOW)["seen"]


def test_unlimited_groups_keep_separate_windows_files_and_owner_order(tmp_path: Path) -> None:
    identities = [f"-{index}" for index in range(1, 46)]
    platform = group_adapter(tmp_path, GroupTransport([[update(index, item=group_message(group=identity,
        person=OWNER if index == 1 else PERSON)) for index, identity in enumerate(identities, 1)]]), configured="all")
    platform.owner_id = OWNER
    platform.collect(NOW)
    listing = platform.group_listing()
    assert len(listing) == 45 and listing[0]["conversation"] == identities[0]
    assert {item["conversation"] for item in listing} == set(identities)
    assert len(list((tmp_path / "telegram_groups").glob("*.json"))) == 45
    for identity in identities[:2]:
        assert open_group(platform, identity=identity)[0].event_id == identity + ":1"
    platform.conversation_done(Scope("group", "telegram", identities[0]))
    assert len(platform.group_listing()) == 44
    assert platform.groups.message(identities[1], "1") is not None
    assert platform.groups.data(NOW)["groups"][identities[1]]["messages"][0]["seen"] is False
    assert set(json.loads(platform.groups.path.read_text(encoding="utf-8"))) == {"aliases", "seen"}


def test_recent_ids_are_bounded_per_group_and_survive_restart(tmp_path: Path) -> None:
    page = [update(number, item=group_message(number)) for number in range(1, 101)]
    platform = group_adapter(tmp_path, GroupTransport([page, [update(101, item=group_message(101)),
        update(102, item=group_message(group=OTHER_GROUP))]]), configured="all")
    platform.collect(NOW)
    restarted = group_adapter(tmp_path, GroupTransport(), configured="all")
    records = restarted.groups.data(NOW)["groups"]
    assert records[GROUP]["recent"] == [GROUP + f":{number}" for number in range(2, 102)]
    assert records[OTHER_GROUP]["recent"] == [OTHER_GROUP + ":1"]


def test_all_mode_runs_real_group_session_and_keeps_memory_bucket(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path / "runtime", transport, configured="all")
    run = runtime(adapters={"telegram": platform}, script=[reply("telegram_group_open", group=GROUP), ChatResult(),
        reply("telegram_group_reply", reply_to="1", text="answer"), ChatResult()])
    run.engine.run(NOW)
    assert len(starts(run)) == 2 and f"Session: group:telegram:{GROUP}" in starts(run)[1]
    assert any(path.startswith("groups/telegram" + GROUP + "/raw/") for path in run.backend.contents)
    assert not platform.group_listing()


@pytest.mark.parametrize("initial,changed", [([GROUP], "all"), ("all", [GROUP])])
def test_configuration_switch_preserves_records_and_applies_new_permissions(
        tmp_path: Path, initial: str | list[str], changed: str | list[str]) -> None:
    page = [update(index, item=group_message(group=identity)) for index, identity in enumerate((GROUP, OTHER_GROUP), 1)]
    collector = group_adapter(tmp_path, GroupTransport([page]), configured=initial)
    collector.collect(NOW)
    platform = group_adapter(tmp_path, GroupTransport([page]), configured=changed)
    platform.collect(NOW)
    expected = {GROUP, OTHER_GROUP} if changed == "all" else {GROUP}
    assert {item["conversation"] for item in platform.group_listing()} == expected
    assert len(platform.groups.data(NOW)["groups"][GROUP]["messages"]) == 1
    rejected = platform.execute(ToolCall("open", "telegram_group_open", {"group": OTHER_GROUP}), Scope("main"))
    assert rejected.error == (changed != "all")
    if changed != "all":
        assert platform.groups.group_path(OTHER_GROUP).exists()


@pytest.mark.parametrize("configured", ["all", [GROUP], []])
def test_blocked_groups_are_never_received_seen_listed_opened_or_replied(
        tmp_path: Path, configured: str | list[str]) -> None:
    transport = GroupTransport([[update(item=group_message(group=OTHER_GROUP))]])
    platform = group_adapter(tmp_path, transport, configured=configured, blocked=[OTHER_GROUP])
    platform.collect(NOW)
    assert platform.groups.data(NOW) == groups.empty() and not platform.groups.path.exists()
    assert not platform.group_listing() and not platform.groups.group_path(OTHER_GROUP).exists()
    assert platform.execute(ToolCall("open", "telegram_group_open", {"group": OTHER_GROUP}), Scope("main")).error
    scope = Scope("group", "telegram", OTHER_GROUP)
    assert not platform.group_messages(scope)
    for name, args in (("telegram_group_read", {"message": "1", "before": 0, "after": 0}),
                       ("telegram_group_reply", {"reply_to": "1", "text": "answer"}),
                       ("telegram_group_reply", {"text": "answer"})):
        assert platform.execute(ToolCall("blocked", name, args), scope).error
    assert not any("/send" in call[1] for call in transport.calls)


def test_blocking_existing_group_removes_file_and_disables_an_existing_window(tmp_path: Path) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
    platform.collect(NOW)
    open_group(platform)
    platform.groups.blocked_groups = frozenset([GROUP])
    scope = Scope("group", "telegram", GROUP)
    assert not platform.group_listing() and not platform.group_messages(scope)
    assert platform.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "answer"}), scope).error
    platform.collect(NOW)
    assert GROUP not in platform.groups.data(NOW)["groups"] and not platform.groups.group_path(GROUP).exists()
    assert not platform.groups.data(NOW)["seen"]


def test_blocking_old_group_filters_new_alias_and_keeps_alias_after_cleanup(tmp_path: Path) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message(migrate_to_chat_id=int(NEW_GROUP)))]]), configured="all")
    platform.collect(NOW)
    restarted = group_adapter(tmp_path, GroupTransport([[update(2, item=group_message(group=NEW_GROUP))]]),
                              configured="all", blocked=[GROUP])
    restarted.collect(NOW)
    assert restarted.groups.data(NOW) == {"groups": {}, "aliases": {NEW_GROUP: GROUP}, "seen": {}}
    assert not restarted.groups.group_path(GROUP).exists() and not restarted.groups.group_path(NEW_GROUP).exists()


@pytest.mark.parametrize("blocked", [GROUP, NEW_GROUP])
def test_blocking_either_migration_identity_rejects_incoming_alias_and_removes_record(
        tmp_path: Path, blocked: str) -> None:
    collector = group_adapter(tmp_path, GroupTransport([[update(item=group_message(migrate_to_chat_id=int(NEW_GROUP)))]]),
                              configured="all")
    collector.collect(NOW)
    platform = group_adapter(tmp_path, GroupTransport([[update(2, item=group_message(group=NEW_GROUP))]]),
                             configured="all", blocked=[blocked])
    assert not platform.groups.allows(GROUP)
    platform.collect(NOW)
    assert platform.groups.data(NOW) == {"groups": {}, "aliases": {NEW_GROUP: GROUP}, "seen": {}}


def test_unconfigured_migration_service_still_records_seen_without_bot_identity(tmp_path: Path) -> None:
    transport = GroupTransport([[update(item=group_message(group=NEW_GROUP, migrate_from_chat_id=int(GROUP)))]])
    platform = group_adapter(tmp_path, transport, configured=[])
    platform.collect(NOW)
    assert set(platform.groups.data(NOW)["seen"]) == {NEW_GROUP}
    assert not platform.groups.data(NOW)["groups"]
    assert all(call[1].endswith("getUpdates") for call in transport.calls)


@pytest.mark.parametrize("direction", ["to", "from", "both"])
@pytest.mark.parametrize("failure", [None, "index", "inbox"])
def test_all_mode_migration_replay_repairs_alias_without_recounting_dropped(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direction: str, failure: str | None) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path, transport, configured="all")
    platform.collect(NOW)
    page = []
    if direction in {"to", "both"}:
        page.append(update(2, item=group_message(2, migrate_to_chat_id=int(NEW_GROUP))))
    if direction in {"from", "both"}:
        page.append(update(3, item=group_message(3, group=NEW_GROUP, migrate_from_chat_id=int(GROUP))))
    page.append(update(4, item=group_message(1, group=NEW_GROUP)))
    transport.pages.append(deepcopy(page))
    write_json = groups.write_json

    def fail(path: Path, value: Json) -> None:
        if (failure == "index" and path == platform.groups.path) or (failure == "inbox" and path == platform.path):
            raise OSError("disk full")
        write_json(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", fail)
        patch.setattr(inbox, "write_json", fail)
        if failure:
            with pytest.raises(OSError):
                platform.collect(NOW)
            assert platform.mailbox["offset"] == 0
            assert json.loads(platform.groups.group_path(GROUP).read_text(encoding="utf-8"))["chat_id"] == NEW_GROUP
        else:
            platform.collect(NOW)
    # Replaying both the migration service update and new-ID messages must converge.
    restarted = group_adapter(tmp_path, GroupTransport([deepcopy(page), deepcopy(page)]), configured="all")
    restarted.collect(NOW)
    data = restarted.groups.data(NOW)
    assert data["aliases"] == {NEW_GROUP: GROUP} and set(data["groups"]) == {GROUP}
    assert data["groups"][GROUP]["dropped"] == 1
    assert [item["message_id"] for item in data["groups"][GROUP]["messages"]] == [1]
    assert open_group(restarted)[0].conversation_id == GROUP
    assert not restarted.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "answer"}),
                                 Scope("group", "telegram", GROUP)).error
    assert restarted.client.transport.body()["chat_id"] == NEW_GROUP


@pytest.mark.parametrize("direction", ["to", "from"])
def test_all_mode_does_not_merge_new_group_that_already_has_a_record(tmp_path: Path, direction: str) -> None:
    page = [update(1, item=group_message(group=GROUP)), update(2, item=group_message(group=NEW_GROUP))]
    message = group_message(3, migrate_to_chat_id=int(NEW_GROUP)) if direction == "to" else group_message(
        3, group=NEW_GROUP, migrate_from_chat_id=int(GROUP))
    platform = group_adapter(tmp_path, GroupTransport([page, [update(3, item=message)]]), configured="all")
    platform.collect(NOW)
    data = platform.groups.data(NOW)
    assert not data["aliases"] and set(data["groups"]) == {GROUP, NEW_GROUP}
    assert all(group["chat_id"] == identity and group["dropped"] == 0 for identity, group in data["groups"].items())


@pytest.mark.parametrize("target", [GROUP, "-999", PERSON, None])
def test_all_mode_classifies_negative_targets_as_groups(tmp_path: Path, target: str | None) -> None:
    platform = group_adapter(tmp_path, GroupTransport(), configured="all")
    error = platform.client.error(400, "CHAT_WRITE_FORBIDDEN", writes=True, target=target)
    assert platform.classify_error(error).kind == ("target_stop" if target and target.startswith("-") else "none")


def test_all_mode_send_error_migration_keeps_reply_window(tmp_path: Path) -> None:
    transport = GroupTransport([[update(item=group_message())]])
    platform = group_adapter(tmp_path, transport, configured="all")
    platform.collect(NOW)
    open_group(platform)
    transport.queue("sendMessage", response({"ok": False, "description": "migrated",
                    "parameters": {"migrate_to_chat_id": int(NEW_GROUP)}}, 400))
    call = ToolCall("send", "telegram_group_reply", {"reply_to": "1", "text": "answer"})
    scope = Scope("group", "telegram", GROUP)
    with pytest.raises(TelegramError) as caught:
        platform.execute(call, scope)
    assert platform.classify_error(caught.value).kind == "none"
    assert platform.groups.message(GROUP, "1") is not None
    assert not platform.execute(call, scope).error and transport.body()["chat_id"] == NEW_GROUP


def test_collection_only_copies_and_writes_changed_groups_and_no_files_when_unchanged(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = GroupTransport([[update(1, item=group_message()), update(2, item=group_message(group=OTHER_GROUP))]])
    platform = group_adapter(tmp_path, transport, configured="all")
    platform.collect(NOW)
    before = platform.groups.data(NOW)
    changed, untouched = before["groups"][GROUP], before["groups"][OTHER_GROUP]
    original_copy, original_write = groups.deepcopy, groups.write_json
    copied: list[object] = []
    written: list[Path] = []

    def copy(value: object) -> object:
        copied.append(value)
        return original_copy(value)

    def write(path: Path, value: Json) -> None:
        written.append(path)
        original_write(path, value)

    monkeypatch.setattr(groups, "deepcopy", copy)
    monkeypatch.setattr(groups, "write_json", write)
    transport.pages.append([update(3, item=group_message(2))])
    platform.collect(NOW)
    assert platform.groups.data(NOW)["groups"][OTHER_GROUP] is untouched
    assert platform.groups.data(NOW)["groups"][GROUP] is not changed
    assert not any(value is before or value is before["groups"] or value is untouched for value in copied)
    assert sum(value is changed for value in copied) == 1
    assert written == [platform.groups.group_path(GROUP), platform.groups.path]
    assert len(changed["messages"]) == 1
    written.clear()
    copied.clear()
    platform.collect(NOW)
    assert not written and not any(value is untouched for value in copied)
    # A duplicate page may rewrite the inbox offset, but no group or index file.
    transport.pages.append([update(3, item=group_message(2))])
    platform.collect(NOW)
    assert not written


@pytest.mark.parametrize("failure", ["first", "second", "index", "inbox"])
@pytest.mark.parametrize("restart", [False, True])
def test_partial_page_failure_replays_all_groups_without_duplicate_messages_or_dropped(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, restart: bool) -> None:
    monkeypatch.setattr(groups, "MAX_MESSAGES", 1)
    page = [update(index, item=group_message(number, group=identity)) for index, (identity, number) in enumerate(
        ((GROUP, 1), (GROUP, 2), (OTHER_GROUP, 1), (OTHER_GROUP, 2)), 1)]
    transport = GroupTransport([deepcopy(page)])
    platform = group_adapter(tmp_path, transport, configured="all")
    original = groups.write_json
    writes: list[str] = []

    def write(path: Path, value: Json) -> None:
        name = "first" if path == platform.groups.group_path(GROUP) else "second" if path == platform.groups.group_path(
            OTHER_GROUP) else "index" if path == platform.groups.path else "inbox"
        writes.append(name)
        if name == failure:
            raise OSError("disk full")
        original(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", write)
        patch.setattr(inbox, "write_json", write)
        with pytest.raises(OSError):
            platform.collect(NOW)
    assert writes == ["first", "second", "index", "inbox"][:["first", "second", "index", "inbox"].index(failure) + 1]
    assert platform.mailbox["offset"] == 0 and len(transport.calls) == 2
    if restart:
        platform = group_adapter(tmp_path, GroupTransport([deepcopy(page)]), configured="all")
    else:
        transport.pages.append(deepcopy(page))
    platform.collect(NOW)
    for group in platform.groups.data(NOW)["groups"].values():
        assert group["dropped"] == 1 and [item["message_id"] for item in group["messages"]] == [2]
    assert len(platform.groups.data(NOW)["groups"]) == 2
    assert json.loads(platform.groups.path.read_text(encoding="utf-8")) == {"aliases": {}, "seen": {}}


@pytest.mark.parametrize("bad_index", [False, True])
def test_corrupt_file_only_affects_itself_and_invalid_filenames_are_ignored(tmp_path: Path, bad_index: bool) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(1, item=group_message()),
        update(2, item=group_message(group=OTHER_GROUP))]]), configured="all")
    platform.collect(NOW)
    broken = platform.groups.path if bad_index else platform.groups.group_path(GROUP)
    broken.write_bytes(b"{broken")
    for name in ("1.json", "-0.json", "-01.json", "-1.bad-old.json", "arbitrary.json", "-9.txt"):
        (tmp_path / "telegram_groups" / name).write_bytes(b"{broken")
    before = snapshot(tmp_path)
    readonly = groups.load(platform.groups.path, NOW, dry_run=True, readonly=True)
    assert snapshot(tmp_path) == before and OTHER_GROUP in readonly["groups"]
    restarted = group_adapter(tmp_path, GroupTransport(), configured="all")
    data = restarted.groups.data(NOW)
    assert set(data["groups"]) == ({GROUP, OTHER_GROUP} if bad_index else {OTHER_GROUP})
    quarantined = list(broken.parent.glob(broken.stem + ".bad-*.json"))
    assert len(quarantined) == 1 and quarantined[0].read_bytes() == b"{broken"
    if not bad_index:
        restarted.client.transport.pages.append([update(3, item=group_message(2))])
        restarted.collect(NOW)
        assert [item["message_id"] for item in restarted.groups.data(NOW)["groups"][GROUP]["messages"]] == [2]


@pytest.mark.parametrize("mode", ["normal", "dry", "check"])
def test_legacy_format_splits_recent_by_alias_and_respects_readonly_modes(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "telegram_groups.json"
    legacy(path)
    before = snapshot(tmp_path)
    data = groups.load(path, NOW, dry_run=mode == "dry", readonly=mode == "check")
    assert data["groups"][GROUP]["recent"] == [GROUP + ":1", NEW_GROUP + ":2"]
    assert data["groups"][OTHER_GROUP]["recent"] == [OTHER_GROUP + ":1"]
    assert "recent" not in data and "groups" in data
    if mode != "normal":
        assert snapshot(tmp_path) == before and not (tmp_path / "telegram_groups").exists()
    else:
        assert json.loads(path.read_text(encoding="utf-8")) == {"aliases": {NEW_GROUP: GROUP}, "seen": {}}
        assert groups.load(path, NOW, dry_run=False) == data
        for identity, group in data["groups"].items():
            assert json.loads((tmp_path / "telegram_groups" / f"{identity}.json").read_text(encoding="utf-8")) == group


@pytest.mark.parametrize("failure", [GROUP, OTHER_GROUP, "index"])
def test_interrupted_legacy_split_restarts_and_existing_group_files_win(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    path = tmp_path / "telegram_groups.json"
    data = legacy(path)
    existing = deepcopy(data["groups"][GROUP])
    existing.update(name="Already saved", dropped=7, recent=[GROUP + ":99"])
    groups.write_group(tmp_path / "telegram_groups" / f"{GROUP}.json", existing)
    write_json = groups.write_json

    def write(file: Path, value: Json) -> None:
        if (failure == "index" and file == path) or file.stem == failure:
            raise OSError("disk full")
        write_json(file, value)

    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", write)
        if failure == GROUP:
            loaded = groups.load(path, NOW, dry_run=False)
        else:
            with pytest.raises(OSError):
                groups.load(path, NOW, dry_run=False)
    loaded = groups.load(path, NOW, dry_run=False)
    assert loaded["groups"][GROUP] == existing
    assert loaded["groups"][OTHER_GROUP]["recent"] == [OTHER_GROUP + ":1"]
    assert "groups" not in json.loads(path.read_text(encoding="utf-8"))


def test_legacy_split_failure_after_first_group_converges_without_existing_files(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "telegram_groups.json"
    expected = legacy(path)
    write_json = groups.write_json

    def fail_second(file: Path, value: Json) -> None:
        if file.stem == OTHER_GROUP:
            raise OSError("disk full")
        write_json(file, value)

    with monkeypatch.context() as patch:
        patch.setattr(groups, "write_json", fail_second)
        with pytest.raises(OSError):
            groups.load(path, NOW, dry_run=False)
    assert (tmp_path / "telegram_groups" / f"{GROUP}.json").exists()
    assert "groups" in json.loads(path.read_text(encoding="utf-8"))
    loaded = groups.load(path, NOW, dry_run=False)
    assert set(loaded["groups"]) == set(expected["groups"])
    assert loaded["groups"][GROUP]["recent"] == [GROUP + ":1", NEW_GROUP + ":2"]


def test_dry_run_inspects_per_group_files_without_quarantine_migration_or_writes(tmp_path: Path) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
    platform.collect(NOW)
    (tmp_path / "telegram_groups" / f"{OTHER_GROUP}.json").write_bytes(b"{broken")
    before = snapshot(tmp_path)
    transport = GroupTransport()
    simulated = group_adapter(tmp_path, transport, configured="all")
    simulated.dry_run = True
    assert len(open_group(simulated)) == 1
    scope = Scope("group", "telegram", GROUP)
    assert simulated.execute(ToolCall("reply", "telegram_group_reply", {"reply_to": "1", "text": "answer"}), scope).data == {"dry_run": True}
    simulated.collect(NOW)
    simulated.conversation_done(scope)
    assert not transport.calls and snapshot(tmp_path) == before


@pytest.mark.parametrize("preserve", [None, "dropped", "migration", "window"])
def test_trim_deletes_only_empty_unneeded_records_and_files(tmp_path: Path, preserve: str | None) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message(mention=False))]]), configured="all")
    platform.collect(NOW)
    data = platform.groups.fork(NOW)
    record = platform.groups.edit(data, GROUP)
    record["messages"] = []
    if preserve == "dropped":
        record["dropped"] = 1
    elif preserve == "migration":
        record["chat_id"] = NEW_GROUP
    elif preserve == "window":
        platform.groups.windows[GROUP] = groups.Window([])
    platform.groups.save(data)
    platform.collect(NOW)
    assert (GROUP in platform.groups.data(NOW)["groups"]) == bool(preserve)
    assert platform.groups.group_path(GROUP).exists() == bool(preserve)


def test_group_directory_and_files_are_private(tmp_path: Path) -> None:
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
    platform.collect(NOW)
    if os.name != "nt":
        assert (tmp_path / "telegram_groups").stat().st_mode & 0o777 == 0o700
        for path in (platform.groups.path, platform.groups.group_path(GROUP), platform.path):
            assert path.stat().st_mode & 0o777 == 0o600


def test_private_modes_are_attempted_and_group_files_use_atomic_replace(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    modes: list[tuple[Path, int]] = []
    replaced: list[Path] = []
    chmod, replace_file = Path.chmod, groups.os.replace

    def mode(path: Path, value: int) -> None:
        modes.append((path, value))
        chmod(path, value)

    def replace_path(source: Path, destination: Path) -> None:
        assert source.parent == destination.parent
        replaced.append(destination)
        replace_file(source, destination)

    monkeypatch.setattr(Path, "chmod", mode)
    monkeypatch.setattr(groups.os, "replace", replace_path)
    platform = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
    platform.collect(NOW)
    assert (tmp_path / "telegram_groups", 0o700) in modes
    assert (platform.groups.group_path(GROUP), 0o600) in modes
    assert (platform.groups.path, 0o600) in modes and (platform.path, 0o600) in modes
    assert replaced[:3] == [platform.groups.group_path(GROUP), platform.groups.path, platform.path]
    assert not list(tmp_path.rglob(".*.json.*"))


@pytest.mark.parametrize("count", [0, 1, 29, 30, 31, 35])
def test_group_prompt_caps_thirty_rows_and_preserves_exact_small_listing(
        runtime: RuntimeFactory, config: InstanceConfig, count: int) -> None:
    run = runtime()
    listing = [{"platform": "telegram", "conversation": f"-{index}", "title": f"Club {index}", "mentions": 1,
                "newest_at": NOW.isoformat()} for index in range(count)]
    # Zero-mention rows do not consume slots or count toward the overflow notice.
    listing.insert(0, {"platform": "telegram", "conversation": "-999", "title": "Quiet club", "mentions": 0,
                       "newest_at": NOW.isoformat()})
    text = user_prompt(Scope("main"), NOW, config.zone, run.engine.budget.view(NOW), {}, [], [], [], [], [],
                       config=config, groups=listing, group_adapters=[GroupAdapter()])
    section = text.split("## Group chats\n", 1)[1].split("\n\n", 1)[0]
    rows = [f'telegram group "Club {index}" · conversation -{index} · 1 new mention, latest 2026-12-04T14:00:00+08:00'
            for index in range(min(count, 30))]
    if count > 30:
        rows.append("(1 more group with new messages is not shown)" if count == 31 else
                    f"({count - 30} more groups with new messages are not shown)")
    assert section == ("\n".join(rows) or "none") + "\nThe list contains no message bodies. Use telegram_group_open to open a group."


@pytest.mark.parametrize("status", ["member", "administrator", "restricted", "left", "kicked", "invalid"])
def test_all_check_group_results_are_advisory_and_readonly(tmp_path: Path, status: str) -> None:
    collector = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
    collector.collect(NOW)
    before = snapshot(tmp_path)
    transport = GroupTransport()
    transport.queue("getChatMember", ok({"status": status}))
    platform = group_adapter(tmp_path, transport, configured="all")
    passed, lines = groups.check(platform.client, "all", platform.groups.path, {**BOT, "can_join_groups": True})
    assert passed and lines[0] == "Telegram groups: all"
    phrase = '"Book club": ok' if status in {"member", "administrator"} else (
        "the bot cannot send messages here" if status == "restricted" else "the bot is not in this group" if status in {"left", "kicked"}
        else "check failed; HTTP")
    assert any(f"Telegram group {GROUP}" in line and phrase in line for line in lines)
    assert snapshot(tmp_path) == before and not any("also seen" in line for line in lines)


def test_all_check_only_contacts_twenty_most_recent_unblocked_records(tmp_path: Path) -> None:
    identities = [f"-{index}" for index in range(1, 26)]
    collector = group_adapter(tmp_path, GroupTransport([[update(index, item=group_message(group=identity,
        date=int(NOW.timestamp()) + index)) for index, identity in enumerate(identities, 1)]]), configured="all")
    collector.collect(NOW)
    before = snapshot(tmp_path)
    transport = GroupTransport()
    platform = group_adapter(tmp_path, transport, configured="all")
    transport.queue("getChat", response({"ok": False, "description": TOKEN}, 403), TransportError(TOKEN))
    passed, lines = groups.check(platform.client, "all", platform.groups.path, {**BOT, "can_join_groups": True}, [identities[-1]])
    actual = [json.loads(call[3])["chat_id"] for call in transport.calls if call[1].endswith("/getChat")]
    assert passed and actual == list(reversed(identities[4:24]))
    assert lines[0] == "Telegram groups: all" and TOKEN not in "\n".join(lines)
    assert not any(identities[-1] + " " in line or identities[-1] + ":" in line for line in lines)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("join", [True, False, None])
@pytest.mark.parametrize("read_all", [True, False, None])
def test_all_check_without_records_explains_join_and_privacy_settings(
        tmp_path: Path, join: bool | None, read_all: bool | None) -> None:
    platform = group_adapter(tmp_path, GroupTransport(), configured="all")
    passed, lines = groups.check(platform.client, "all", platform.groups.path,
                                {**BOT, "can_join_groups": join, "can_read_all_group_messages": read_all})
    assert passed and lines[0] == "Telegram groups: all"
    assert ("Telegram: the bot cannot be added to groups. Send /setjoingroups to @BotFather and choose Enable." in lines) == (join is not True)
    assert any("privacy mode is on" in line for line in lines) == (read_all is not True)
    assert not platform.client.transport.calls and not tmp_path.joinpath("telegram_groups.json").exists()


@pytest.mark.parametrize("configured", ["all", [GROUP]])
@pytest.mark.parametrize("statuses,warning", [(["administrator", "creator"], False),
    (["member", "administrator"], True), (["restricted", "member"], True)])
def test_privacy_warning_keeps_existing_membership_rules_in_both_modes(
        tmp_path: Path, configured: str | list[str], statuses: list[str], warning: bool) -> None:
    collector = group_adapter(tmp_path, GroupTransport([[update(1, item=group_message()),
        update(2, item=group_message(group=OTHER_GROUP))]]), configured="all")
    collector.collect(NOW)
    transport = GroupTransport()
    transport.queue("getChatMember", *[ok({"status": status, "can_send_messages": True}) for status in statuses])
    platform = group_adapter(tmp_path, transport, configured="all")
    _, lines = groups.check(platform.client, configured, platform.groups.path,
                            {**BOT, "can_join_groups": True, "can_read_all_group_messages": False})
    assert any("privacy mode is on" in line for line in lines) == warning


@pytest.mark.parametrize("configured", ["all", [GROUP]])
def test_check_ignores_blocked_record_and_seen_aliases_without_printing_ids(
        tmp_path: Path, configured: str | list[str]) -> None:
    path = tmp_path / "telegram_groups.json"
    data = legacy(path)
    data["seen"][NEW_GROUP] = {"name": "Excluded", "at": NOW.isoformat()}
    groups.write_json(path, data)
    platform = group_adapter(tmp_path, GroupTransport(), configured="all")
    before = snapshot(tmp_path)
    passed, lines = groups.check(platform.client, configured, path, BOT, [GROUP])
    assert passed and not any(GROUP in line or NEW_GROUP in line for line in lines)
    assert all(json.loads(call[3])["chat_id"] != GROUP for call in platform.client.transport.calls)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("legacy_format", [False, True])
def test_cli_all_mode_keeps_group_failures_advisory_and_legacy_storage_readonly(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], legacy_format: bool) -> None:
    path = tmp_path / "telegram_groups.json"
    if legacy_format:
        legacy(path)
    else:
        collector = group_adapter(tmp_path, GroupTransport([[update(item=group_message())]]), configured="all")
        collector.collect(NOW)
    before = snapshot(tmp_path)
    transport = GroupTransport()
    transport.queue("getMe", ok({**BOT, "can_join_groups": False, "can_read_all_group_messages": False}))
    transport.queue("getChatMember", ok({"status": "left"}), ok({"status": "kicked"}))
    platform = group_adapter(tmp_path, transport, configured="all")
    selected = replace(config, adapters={"telegram": settings(groups="all")}, data_dir=str(tmp_path))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 0
    output = capsys.readouterr().out
    assert "Telegram groups: all" in output and "cannot be added to groups" in output and "privacy mode is on" in output
    assert "the bot is not in this group" in output and "also seen" not in output
    assert not any(call[1].endswith("getUpdates") for call in transport.calls)
    assert TOKEN not in output and snapshot(tmp_path) == before


@pytest.mark.parametrize("failure", ["identity", "webhook"])
def test_cli_all_mode_still_fails_for_bot_or_webhook_errors(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], failure: str) -> None:
    transport = GroupTransport()
    if failure == "identity":
        transport.queue("getMe", response({"ok": False, "description": TOKEN}, 401))
    else:
        transport.queue("getWebhookInfo", ok({"url": "https://webhook.example.invalid/hook"}))
    platform = group_adapter(tmp_path, transport, configured="all")
    selected = replace(config, adapters={"telegram": settings(groups="all")}, data_dir=str(tmp_path))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 1
    output = capsys.readouterr().out
    assert "Telegram groups: all" in output and TOKEN not in output
    expected = "check failed; HTTP 401" if failure == "identity" else "a webhook is set"
    assert expected in output
    assert not snapshot(tmp_path)
