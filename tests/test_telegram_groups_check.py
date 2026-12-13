"""Read-only group diagnostics, privacy warnings and sanitized CLI output."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW
from tests.fakes.groups import GROUP
from tests.fakes.telegram import TOKEN, ok, settings, update
from tests.fakes.telegram_groups import BOT, NEW_GROUP, OTHER_GROUP, GroupTransport, group_adapter, group_message
from tests.fakes.transport import response
from vessel.adapters.telegram import groups
from vessel.config import InstanceConfig
from vessel.http import HttpResponse, TransportError


@pytest.mark.parametrize("status,can_send,expected,phrase", [
    ("member", None, 0, '"Book club": ok'),
    ("administrator", None, 0, '"Book club": ok'),
    ("creator", None, 0, '"Book club": ok'),
    ("restricted", True, 0, '"Book club": ok'),
    ("restricted", False, 1, "the bot cannot send messages here"),
    ("restricted", None, 1, "the bot cannot send messages here"),
    ("left", None, 1, "the bot is not in this group"),
    ("kicked", None, 1, "the bot is not in this group"),
])
def test_check_group_membership_outputs_and_no_message_collection(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], status: str, can_send: bool | None, expected: int, phrase: str) -> None:
    transport = GroupTransport()
    transport.queue("getChatMember", ok({"status": status, **({"can_send_messages": can_send} if can_send is not None else {})}))
    platform = group_adapter(tmp_path / "data", transport)
    selected = replace(config, adapters={"telegram": settings(groups=[GROUP])}, data_dir=str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    result = entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"])
    output = capsys.readouterr().out
    assert result == expected
    prefix = f"Telegram group {GROUP}" + (" " if phrase.startswith('"') else ": ")
    assert prefix + phrase in output
    assert [call[1].rsplit("/", 1)[1] for call in transport.calls] == ["getMe", "getWebhookInfo", "getChat", "getChatMember"]
    assert transport.body(2) == {"chat_id": GROUP} and transport.body(3) == {"chat_id": GROUP, "user_id": BOT["id"]}
    assert TOKEN not in output and not (tmp_path / "data").exists()


@pytest.mark.parametrize("read_all,statuses,warning", [
    (True, ["member"], False), (False, ["member"], True), (None, ["member"], True),
    (False, ["administrator", "creator"], False), (False, ["administrator", "member"], True),
])
def test_privacy_mode_warns_only_when_at_least_one_configured_group_is_not_admin(
        tmp_path: Path, read_all: bool | None, statuses: list[str], warning: bool) -> None:
    transport = GroupTransport()
    transport.queue("getChatMember", *[ok({"status": status}) for status in statuses])
    platform = group_adapter(tmp_path, transport)
    me = {**BOT, "can_read_all_group_messages": read_all}
    passed, lines = groups.check(platform.client, [GROUP, OTHER_GROUP][:len(statuses)], platform.groups.path, me)
    assert passed
    warnings = [line for line in lines if "privacy mode is on" in line]
    assert bool(warnings) == warning
    if warning:
        assert warnings == ["Telegram: privacy mode is on, so most group messages cannot be collected. "
            "Send /setprivacy to @BotFather, choose Disable, then remove the bot from the group and add it again."]


@pytest.mark.parametrize("method,failure", [
    ("getChat", response({"ok": False, "description": TOKEN}, 403)),
    ("getChatMember", TransportError(TOKEN)),
    ("getChat", ok(None)), ("getChatMember", ok({"status": TOKEN})),
])
def test_group_check_failures_are_sanitized_and_do_not_skip_other_groups(
        tmp_path: Path, method: str, failure: HttpResponse | Exception) -> None:
    transport = GroupTransport()
    transport.queue(method, failure)
    platform = group_adapter(tmp_path, transport)
    passed, lines = groups.check(platform.client, [GROUP, OTHER_GROUP], platform.groups.path, BOT)
    assert not passed and any(f"Telegram group {GROUP}: check failed; HTTP" in line for line in lines)
    assert any(f'Telegram group {OTHER_GROUP} "Book club": ok' == line for line in lines)
    assert TOKEN not in "\n".join(lines)


@pytest.mark.parametrize("configured", [[], [GROUP]])
def test_seen_groups_print_with_or_without_configuration_and_readonly_files(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], configured: list[str]) -> None:
    directory = tmp_path / "data"
    collection = GroupTransport([[update(item=group_message(group=OTHER_GROUP,
        chat={"id": int(OTHER_GROUP), "type": "group", "title": "Club\n\x00 " + TOKEN}))]])
    collector = group_adapter(directory, collection, configured=[])
    collector.collect(NOW)
    before = collector.groups.path.read_bytes()
    transport = GroupTransport()
    platform = group_adapter(directory, transport, configured=configured)
    selected = replace(config, adapters={"telegram": settings(groups=configured)}, data_dir=str(directory))
    monkeypatch.setenv("EXAMPLE_TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform)
    assert entry.main(["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]) == 0
    output = capsys.readouterr().out
    assert f'Telegram: also seen in group {OTHER_GROUP} "Club [redacted]" (not in adapters.telegram.groups)' in output
    assert TOKEN not in output and collector.groups.path.read_bytes() == before
    assert all(not call[1].endswith("getUpdates") for call in transport.calls)


@pytest.mark.parametrize("configured,unlisted", [
    ([NEW_GROUP], False), ([GROUP, NEW_GROUP], False), ([GROUP], False),
    ([], True), ([OTHER_GROUP], True),
])
def test_seen_group_check_prefers_configured_id_before_saved_migration_alias(
        tmp_path: Path, configured: list[str], unlisted: bool) -> None:
    collector = group_adapter(tmp_path, GroupTransport([
        [update(item=group_message(migrate_to_chat_id=int(NEW_GROUP)))],
    ]))
    collector.collect(NOW)
    data = collector.groups.data(NOW)
    data["seen"][NEW_GROUP] = {"name": "Book club", "at": NOW.isoformat()}
    collector.groups.save(data)
    before = collector.groups.path.read_bytes()

    transport = GroupTransport()
    restarted = group_adapter(tmp_path, transport, configured=configured)
    passed, lines = groups.check(restarted.client, configured, restarted.groups.path, BOT)
    assert passed
    notices = [line for line in lines if "not in adapters.telegram.groups" in line]
    expected = f'Telegram: also seen in group {NEW_GROUP} "Book club" (not in adapters.telegram.groups)'
    assert notices == ([expected] if unlisted else [])
    assert all(f'Telegram group {identity} "Book club": ok' in lines for identity in configured)
    assert restarted.groups.path.read_bytes() == before
    assert all(call[1].rsplit("/", 1)[1] in {"getChat", "getChatMember"} for call in transport.calls)


def test_check_corrupt_file_does_not_quarantine_and_uses_saved_migration_alias(tmp_path: Path) -> None:
    path = tmp_path / "telegram_groups.json"
    path.write_text("broken", encoding="utf-8")
    transport = GroupTransport()
    platform = group_adapter(tmp_path, transport)
    assert groups.check(platform.client, [], path, BOT) == (True, [])
    assert path.read_text(encoding="utf-8") == "broken" and not list(tmp_path.glob("*.bad-*"))
    data = groups.empty()
    platform.groups.migrate(data, GROUP, NEW_GROUP)
    groups.write_json(path, data)
    before = path.read_bytes()
    passed, lines = groups.check(platform.client, [GROUP], path, BOT)
    assert passed and f'Telegram group {GROUP} "Book club": ok' in lines
    assert all(transport.body(index)["chat_id"] == NEW_GROUP for index in range(len(transport.calls)))
    assert path.read_bytes() == before
