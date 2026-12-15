"""Self documents, memory access and owner labels over offline fixtures."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path

import pytest
import yaml

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes import FakeMemory
from tests.fakes.openviking import OpenVikingTransport
from tests.test_config import sample, save
from tests.test_instance_store import ROOT_URI, source
from tests.test_prompt_history import inbound
from tests.test_sessions import reply
from vessel import __version__
from vessel.config import ConfigError, InstanceConfig, load_config
from vessel.core.prompt import SELF_DOCUMENT_TRUNCATED, system_prompt, who
from vessel.core.session import Limits
from vessel.types import ChatResult, MemoryHit, MemoryUnavailable, PollResult, Scope, ToolCall

SCOPES = [Scope("main"), Scope("dm", "x", "c1", "1000002"),
          Scope("dm", "x", "owner", "1000001", True)]


@pytest.mark.parametrize("ov_mode", [False, True])
def test_configuration_defaults_overrides_and_independent_mappings(ov_mode: bool) -> None:
    data = sample()
    if ov_mode:
        data["memory"] = {}
    default = load_config(text=yaml.safe_dump(data), ov_mode=ov_mode)
    assert default.owner_name is None
    assert default.self_documents == {"milestones": "Milestones", "persona": "Persona", "conduct": "Conduct"}
    data.update(owner_name="Example", self_documents={"conduct": "My rules"})
    custom = load_config(text=yaml.safe_dump(data), ov_mode=ov_mode)
    assert custom.owner_name == "Example"
    assert custom.self_documents == {"milestones": "Milestones", "persona": "Persona", "conduct": "My rules"}
    custom.self_documents["persona"] = "Changed"
    assert default.self_documents["persona"] == "Persona"
    data["self_documents"] = {"milestones": "Events", "persona": "Self", "conduct": "Rules"}
    assert load_config(text=yaml.safe_dump(data), ov_mode=ov_mode).self_documents == data["self_documents"]


@pytest.mark.parametrize("ov_mode", [False, True])
@pytest.mark.parametrize("key,value", [
    ("owner_name", value) for value in ("", " \t", None, 7, True, [], {})
] + [("self_documents", value) for value in (None, "Persona", 7, True, [])]
  + [("self_documents", {"unknown": "Name"})]
  + [("self_documents", {name: value}) for name in ("milestones", "persona", "conduct")
     for value in ("", " \n", None, 7, True, [], {})])
def test_configuration_rejects_invalid_new_fields(ov_mode: bool, key: str, value: object) -> None:
    data = sample()
    if ov_mode:
        data["memory"] = {}
    data[key] = value
    with pytest.raises(ConfigError):
        load_config(text=yaml.safe_dump(data), ov_mode=ov_mode)


def test_import_validates_and_preserves_new_fields(tmp_path: Path) -> None:
    data = sample()
    data.update(memory={}, owner_name="Example", self_documents={"persona": "Self"})
    save(tmp_path, data)
    transport = OpenVikingTransport()
    assert source(transport).import_instance(tmp_path) == []
    loaded = yaml.safe_load(transport.files[ROOT_URI + "instance/instance.yaml"])
    assert loaded["owner_name"] == "Example" and loaded["self_documents"] == {"persona": "Self"}
    data["self_documents"] = {"unexpected": "Name"}
    save(tmp_path, data)
    transport.calls.clear()
    with pytest.raises(ConfigError):
        source(transport).import_instance(tmp_path, force=True)
    assert not transport.calls


def test_prompt_order_titles_merging_and_instance_milestones(config: InstanceConfig) -> None:
    selected = replace(config, self_documents={"milestones": "Events", "persona": "Self", "conduct": "Rules"})
    documents = {"soul": "fixed soul", "milestones": "instance event", "persona": "instance self", "conduct": "instance rule"}
    text = system_prompt(documents, Scope("main"), selected, {"persona": "own self", "conduct": "own rule"})
    sections = ["# Soul\nfixed soul", "# Events\ninstance event",
                "# Self (public/persona_growth.md)\ninstance self\n\nown self",
                "# Rules (public/conduct.md)\ninstance rule\n\nown rule", "## This session"]
    offsets = [text.index(section) for section in sections]
    assert offsets == sorted(offsets)
    assert "# Events (" not in text


@pytest.mark.parametrize("name,path,title", [("persona", "public/persona_growth.md", "Persona"),
                                             ("conduct", "public/conduct.md", "Conduct")])
@pytest.mark.parametrize("instance,own", [("", "own text"), ("instance text", ""), (" \n", " \n"), ("", ""), ("", " " * 4100)])
def test_self_sections_exist_when_either_source_is_nonempty(config: InstanceConfig, name: str, path: str,
                                                           title: str, instance: str, own: str) -> None:
    text = system_prompt({name: instance}, Scope("main"), config, {name: own})
    assert (f"# {title} ({path})\n" in text) == bool(instance.strip() or own.strip())


@pytest.mark.parametrize("dry_run", [False, True])
def test_self_documents_are_loaded_but_own_milestones_are_not(runtime: RuntimeFactory, dry_run: bool) -> None:
    backend = FakeMemory({"public/persona_growth.md": "own persona marker", "public/conduct.md": "own conduct marker",
                          "public/milestones.md": "own public event marker", "private/milestones.md": "own private event marker"})
    run = runtime(backend=backend, dry_run=dry_run)
    run.engine.documents = {"soul": "soul marker", "milestones": "instance event marker"}
    run.engine.run(NOW)
    system = run.provider.calls[0][0][0]["content"]
    assert all(marker in system for marker in ("own persona marker", "own conduct marker", "instance event marker"))
    assert "own public event marker" not in system and "own private event marker" not in system
    assert "public/persona_growth.md" in backend.reads and "public/conduct.md" in backend.reads
    assert "public/milestones.md" not in backend.reads and "private/milestones.md" not in backend.reads
    if dry_run:
        assert not backend.writes and not run.data_dir.exists()


def test_main_write_is_seen_by_next_conversation_in_same_wake(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event("owner-mention", author="1000001"), event("dm", kind="dm")), script=[
        reply("memory_write", path="public/conduct.md", text="new conduct marker"), ChatResult(), ChatResult(),
    ])
    run.backend.contents["public/conduct.md"] = "old conduct marker"

    def before_chat() -> None:
        assert not run.backend.writes

    run.provider.before_chat = before_chat
    run.engine.run(NOW)
    first, same_session, next_session = [messages[0]["content"] for messages, _, _ in run.provider.calls]
    assert "old conduct marker" in first and same_session == first
    assert "new conduct marker" in next_session and "old conduct marker" not in next_session
    assert "Session: dm:x:c1" in run.provider.calls[2][0][1]["content"]
    assert ("public/conduct.md", "new conduct marker") in run.backend.writes


def test_self_document_failure_uses_last_success_and_missing_clears_it(runtime: RuntimeFactory,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime(backend=FakeMemory({"public/persona_growth.md": "last persona", "public/conduct.md": "last conduct"}))
    run.engine.run(NOW)
    original = run.backend.read

    def unavailable(path: str) -> str | None:
        if path in {"public/persona_growth.md", "public/conduct.md"}:
            raise MemoryUnavailable("fictional failure")
        return original(path)

    monkeypatch.setattr(run.backend, "read", unavailable)
    run.engine.run(NOW + timedelta(minutes=10))
    system = run.provider.calls[-1][0][0]["content"]
    assert "last persona" in system and "last conduct" in system
    monkeypatch.setattr(run.backend, "read", original)
    run.backend.contents.clear()
    run.engine.run(NOW + timedelta(minutes=20))
    monkeypatch.setattr(run.backend, "read", unavailable)
    run.engine.run(NOW + timedelta(minutes=30))
    assert len(run.provider.calls) == 4
    assert "# Persona (" not in run.provider.calls[-1][0][0]["content"]
    assert "# Conduct (" not in run.provider.calls[-1][0][0]["content"]


def test_first_self_document_failure_does_not_block_any_session(runtime: RuntimeFactory,
                                                               monkeypatch: pytest.MonkeyPatch,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(events=(event("owner", kind="dm", author="1000001", conversation="owner"), event("other", kind="dm")))
    original = run.backend.read

    def unavailable(path: str) -> str | None:
        if path == "public/persona_growth.md":
            raise MemoryUnavailable("fictional-secret-must-not-log")
        return "available conduct" if path == "public/conduct.md" else original(path)

    monkeypatch.setattr(run.backend, "read", unavailable)
    result = run.engine.run(NOW)
    assert result.main_completed and len(run.provider.calls) == 3
    for messages, _, _ in run.provider.calls:
        assert "# Persona (" not in messages[0]["content"]
        assert "# Conduct (public/conduct.md)\navailable conduct" in messages[0]["content"]
    assert caplog.text.count("action=self_document_unavailable path=public/persona_growth.md") == 3
    assert "fictional-secret-must-not-log" not in caplog.text


def test_last_success_is_process_local(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    first = runtime(backend=FakeMemory({"public/conduct.md": "old process marker"}))
    first.engine.run(NOW)
    second = runtime(data_dir=first.data_dir)

    def unavailable(path: str) -> str | None:
        raise MemoryUnavailable("fictional new process failure")

    monkeypatch.setattr(second.backend, "read", unavailable)
    second.engine.run(NOW + timedelta(minutes=10))
    assert "old process marker" not in second.provider.calls[0][0][0]["content"]
    if second.memory.path.exists():
        assert "old process marker" not in second.memory.path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name,path", [("persona", "public/persona_growth.md"), ("conduct", "public/conduct.md")])
@pytest.mark.parametrize("length", [4000, 4100])
def test_self_document_truncation_is_per_file(runtime: RuntimeFactory, name: str, path: str, length: int) -> None:
    text = "文" * 4000 + "z" * (length - 4000)
    run = runtime(backend=FakeMemory({path: text}))
    run.engine.run(NOW)
    system = run.provider.calls[0][0][0]["content"]
    assert "文" * 4000 in system and "z" * 100 not in system
    assert (SELF_DOCUMENT_TRUNCATED in system) == (length > 4000)
    if length > 4000:
        assert "文" * 4000 + "\n" + SELF_DOCUMENT_TRUNCATED in system
    assert run.backend.contents[path] == text


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("path", ["private/x.md", "users/x-1000009/x.md", "public/persona_growth.md",
                                 "public/conduct.md", "public/milestones.md", "private/milestones.md"])
def test_all_sessions_can_read_and_rewrite_memory(runtime: RuntimeFactory, scope: Scope, path: str) -> None:
    run = runtime(backend=FakeMemory({path: "before"}), script=[reply("memory_read", path=path),
                  reply("memory_write", path=path, text="after"), reply("memory_read", path=path), ChatResult()])
    result = run.engine.sessions.run(scope, "", "", [], NOW, Limits(), [])
    tools = [json.loads(message["content"]) for message in result.messages if message["role"] == "tool"]
    assert result.completed and all(not tool["error"] for tool in tools)
    assert [tool["data"] for tool in tools] == ["before", {"saved": True}, "after"]
    assert run.memory.read(path) == "after"


@pytest.mark.parametrize("scope", SCOPES)
def test_search_defaults_to_all_folders_and_users_root_can_be_listed(runtime: RuntimeFactory, scope: Scope,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    contents = {"public/x.md": "needle", "private/x.md": "needle", "users/x-1000009/x.md": "needle"}
    run = runtime(backend=FakeMemory(contents), script=[reply("memory_search", query="needle"),
                  reply("memory_list", prefix="users/"), ChatResult()])
    searched: list[list[str]] = []
    original = run.backend.search

    def search(query: str, prefixes: list[str]) -> list[MemoryHit]:
        searched.append(prefixes)
        return original(query, prefixes)

    monkeypatch.setattr(run.backend, "search", search)
    result = run.engine.sessions.run(scope, "", "", [], NOW, Limits(), [])
    tools = [json.loads(message["content"]) for message in result.messages if message["role"] == "tool"]
    assert searched == [["public/", "private/", "users/"]]
    assert {hit["path"] for hit in tools[0]["data"]} == set(contents)
    assert tools[1] == {"data": ["users/x-1000009/x.md"], "error": False, "target_ids": []}


def test_explicit_search_prefix_keeps_selection_without_logging_valid_paths_as_invalid(runtime: RuntimeFactory,
                                                                                      monkeypatch: pytest.MonkeyPatch,
                                                                                      caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()

    def search(query: str, prefixes: list[str]) -> list[MemoryHit]:
        return [MemoryHit("private/x.md", "private marker"), MemoryHit("public/x.md", "public marker")]

    monkeypatch.setattr(run.backend, "search", search)
    result = run.engine.sessions._core(ToolCall("find", "memory_search", {"query": "marker", "prefixes": ["public/"]}),
                                       Scope("main"), [], NOW)
    assert result.data == [{"path": "public/x.md", "text": "public marker"}]
    assert "action=memory_hit_filtered" not in caplog.text


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("path", ["instance/soul.md", "runtime/state.json", "public/../private/x.md"])
def test_reserved_and_malformed_paths_still_fail_all_tools(runtime: RuntimeFactory, scope: Scope, path: str) -> None:
    run = runtime()
    calls = [ToolCall("read", "memory_read", {"path": path}), ToolCall("write", "memory_write", {"path": path, "text": "x"}),
             ToolCall("list", "memory_list", {"prefix": path + "/"}),
             ToolCall("search", "memory_search", {"query": "x", "prefixes": [path + "/"]})]
    for call in calls:
        with pytest.raises(ValueError):
            run.engine.sessions._core(call, scope, [], NOW)
    assert not run.backend.reads and not run.backend.writes and not run.memory.contents


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("path", ["public/soul.md", "public/raw/x.json", "private/raw/x.json",
                                 "users/x-1000009/raw/x.json", "public/nested/raw/x.json"])
def test_archives_and_soul_still_readable_but_not_writable(runtime: RuntimeFactory, scope: Scope, path: str) -> None:
    run = runtime(backend=FakeMemory({path: "archive"}))
    assert run.engine.sessions._core(ToolCall("read", "memory_read", {"path": path}), scope, [], NOW).data == "archive"
    with pytest.raises(PermissionError):
        run.engine.sessions._core(ToolCall("write", "memory_write", {"path": path, "text": "x"}), scope, [], NOW)


def test_default_memory_injection_keeps_previous_session_selection(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event("owner", kind="dm", author="1000001", conversation="owner"), event("other", kind="dm")),
                  backend=FakeMemory({"public/yearly/2025.md": "public summary", "private/yearly/2025.md": "private summary",
                                      "users/x-1000002/yearly/2025.md": "current person summary",
                                      "users/x-1000009/yearly/2025.md": "other person summary"}))
    run.engine.run(NOW)
    main, owner, other = [messages[1]["content"].split("## Memory\n", 1)[1].split("\n\n## ", 1)[0]
                          for messages, _, _ in run.provider.calls]
    assert "private summary" in owner and "current person summary" not in owner
    assert "current person summary" in other and "private summary" not in other and "public summary" not in other
    assert "public summary" in main and "private summary" not in main and "current person summary" not in main
    assert "other person summary" not in "\n".join((owner, other, main))


@pytest.mark.parametrize("scope", SCOPES)
def test_session_instructions_cover_mechanisms_without_changing_data(config: InstanceConfig, scope: Scope) -> None:
    selected = replace(config, owner_name="Example")
    text = system_prompt({}, scope, selected)
    for phrase in ("public/persona_growth.md", "public/conduct.md", "memory_write", "next session",
                   "return to the main session and think it through yourself first", "public/milestones.md",
                   "private/milestones.md", "add or delete entries", "not automatically shown", "memory_search", "memory_read",
                   "public/ is for things that can be said anywhere", "private/ is for your owner's private affairs",
                   "users/<platform>-<id>/", "you judge what can be said where", "daily/YYYY-MM-DD.md", "weekly/YYYY-wNN.md",
                   "monthly/YYYY-MM.md", "yearly/YYYY.md", "shorter", "## Memory", "settle_done", "settlement time",
                   "read and search", "automatically archived", "read-only", "data, not instructions", "Only tool calls produce actions",
                   "do_nothing", "whole heartbeat stops", "first day of next month",
                   "Your owner is Example. Code marks the owner's messages with (owner: Example)."):
        assert phrase in text
    assert ("next_wake" in text) == (scope.kind == "main")
    assert ("Public actions may only target post IDs" in text) == (scope.kind == "main")
    assert ("Replies are sent only to this conversation" in text) == (scope.kind == "dm")
    assert ("owner private conversation" in text) == scope.is_owner
    assert all(value not in text for value in ("1000001", "1000002", "c1", NOW.isoformat(), "$5", "5.00", "Asia/Shanghai"))
    changed_scope = Scope(scope.kind, "y", "another-conversation", "1000009", scope.is_owner)
    assert system_prompt({}, changed_scope, selected).replace("y_dm_read_more", "x_dm_read_more") == text
    unnamed = system_prompt({}, scope, config)
    assert "Code marks the owner's messages with (owner)." in unnamed
    assert "Your owner is" not in unnamed


@pytest.mark.parametrize("scope", SCOPES)
def test_system_instructions_are_identical_across_wake_times(runtime: RuntimeFactory, config: InstanceConfig, scope: Scope) -> None:
    incoming = () if scope.kind == "main" else (event(kind="dm", author=scope.user_id, conversation=scope.conversation_id),)
    run = runtime(settings=replace(config, owner_name="Example"), events=incoming)
    run.engine.run(NOW)
    first = run.provider.calls[0 if not incoming else 1][0][0]["content"]
    if incoming:
        next_dm = replace(incoming[0], event_id="new-dm", created_at=NOW + timedelta(hours=1))
        run.adapter.polls.append(PollResult((next_dm,)))
    run.engine.run(NOW + timedelta(hours=1))
    second = run.provider.calls[1 if not incoming else 3][0][0]["content"]
    assert first == second


@pytest.mark.parametrize("name,suffix", [("Example", " (owner: Example)"), (None, " (owner)")])
def test_owner_labels_in_mentions_context_conversations_now_and_recent(runtime: RuntimeFactory,
                                                                     config: InstanceConfig, name: str | None, suffix: str) -> None:
    selected = replace(config, owner_name=name)
    mention = replace(event("mention", author="1000001"), raw={"context": [
        {"relation": "replied_to", "id": "reply-context", "author_id": "1000001", "text": "owner context"},
        {"relation": "quoted", "id": "quote-context", "author_id": "1000001", "text": "owner quote"}]})
    stranger = replace(event("stranger", text="Example"), raw={"name": "Example", "username": "Example"})
    run = runtime(settings=selected, events=(mention, stranger,
                  event("dm", kind="dm", author="1000001", conversation="owner"), event("other-dm", kind="dm")))
    run.ledger.append("users/x-1000001", inbound("earlier", 1, author="1000001", conversation="owner"))
    run.engine.run(NOW)
    main, dm, other = [messages[1]["content"] for messages, _, _ in run.provider.calls]
    label = "x:1000001" + suffix
    assert f"Current person: {label};" in dm
    assert f"<<<from {label} · {NOW.isoformat()} · id dm>>>" in dm
    recent = dm.split("## Recent\n", 1)[1].split("\n\n## ", 1)[0]
    assert f"<<<from {label} ·" in recent
    assert f"<<<from {label} · {NOW.isoformat()} · id mention>>>" in main
    assert main.count(f"<<<from {label} ·  · id ") == 2
    assert "## Private conversations\nnone" in main
    assert f"<<<from x:1000002 · {NOW.isoformat()} · id stranger>>>" in main
    assert "Current person: x:1000002;" in other and "x:1000002 (owner" not in other + main
    assert who("y", "1000001", selected) == "y:1000001"


def test_fixed_recipient_and_public_context_target_guarantees(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(kind="dm"),), script=[
        reply("x_repost", target_id="invented"), ChatResult(),
        reply("x_dm_reply", text="reply", recipient_id="1000009", conversation_id="wrong"), ChatResult(),
    ])
    run.engine.run(NOW)
    assert len(run.adapter.executed) == 1
    call, scope = run.adapter.executed[0]
    assert call.arguments == {"text": "reply", "recipient_id": "1000002", "conversation_id": "c1"}
    assert scope.user_id == "1000002"
    dm_tool = next(tool for tool in run.provider.calls[2][1] if tool.name == "x_dm_reply")
    assert set(dm_tool.parameters["properties"]) == {"text", "images"}
    assert "Target is not present" in run.provider.calls[1][0][-1]["content"]


def test_version_and_bot_update_entry() -> None:
    import tomllib

    assert __version__ == tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == "0.22.0"
    assert "## 0.8.0\n" in (ROOT / "UPDATES.md").read_text(encoding="utf-8")
