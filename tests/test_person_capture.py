"""Per-person capture contents, policies, old queues and failure isolation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeProvider
from tests.fakes.openviking import OpenVikingTransport
from tests.test_session_capture import capture, record
from tests.test_sessions import reply
from vessel.core.heartbeat import event_data
from vessel.core.state import StateStore, atomic_write
from vessel.memory.ov_sessions import clean_id, event_message, memory_policy, session_id
from vessel.types import CaptureKind, ChatResult, Json, Scope, SessionRecord, ToolSpec


def user_text(message: Json) -> str:
    return message["parts"][0]["text"]


def test_main_splits_mentions_by_author_and_only_copies_their_operations(runtime: RuntimeFactory) -> None:
    events = (event("a1", text="A first", at=NOW - timedelta(minutes=3)),
              event("a2", text="A second", at=NOW - timedelta(minutes=2)),
              event("b1", author="1000003", text="B first", at=NOW - timedelta(minutes=1)))
    run = runtime(events=events, script=[reply("x_reply", target_id="a1", text="A reply"), ChatResult(text="main-only-marker")])
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    limits = run.engine.run(NOW)
    assert [item.kind for item in limits.captures] == ["main", "public", "public"]
    main = transport.sessions["vessel-example-name-main-2026-12"]["messages"]
    a = transport.sessions["vessel-example-name-x-1000002-public-2026-12"]["messages"]
    b = transport.sessions["vessel-example-name-x-1000003-public-2026-12"]["messages"]
    assert [user_text(item) for item in a if item["role"] == "user"] == ["A first", "A second"]
    assert [item["created_at"] for item in a if item["role"] == "user"] == [event.created_at.isoformat() for event in events[:2]]
    assert all(item["peer_id"] == "x-1000002-public" for item in a if item["role"] == "user")
    assert len(a) == 3 and a[2]["role"] == "assistant" and len(a[2]["parts"]) == 1
    part = a[2]["parts"][0]
    assert part["tool_name"] == "x_reply" and part["tool_input"] == {"target_id": "a1", "text": "A reply"}
    assert part["tool_status"] == "completed" and json.loads(part["tool_output"])["error"] is False
    assert len(b) == 1 and user_text(b[0]) == "B first" and b[0]["peer_id"] == "x-1000003-public"
    assert all("peer_id" not in message for message in main)
    assert "main-only-marker" in json.dumps(main) and "main-only-marker" not in json.dumps([a, b])
    assert not any("commit" in call[1] for call in transport.calls)


@pytest.mark.parametrize("relation,label", [("replied_to", "In reply to"), ("quoted", "Quoting")])
def test_public_event_context_is_prefixed_and_truncated(runtime: RuntimeFactory, relation: str, label: str) -> None:
    item = replace(event(text="mention-original"), raw={"context": [
        {"relation": relation, "id": "context-id", "author_id": "1000004", "text": "x" * 280 + "discard-marker"}]})
    run = runtime(events=(item,))
    limits = run.engine.run(NOW)
    public = next(record for record in limits.captures if record.kind == "public")
    assert user_text(public.messages[0]) == f'[{label} x:1000004: "' + "x" * 280 + '"]\nmention-original'
    assert "discard-marker" not in user_text(public.messages[0])


def test_dm_records_only_original_events_and_all_assistant_parts(runtime: RuntimeFactory) -> None:
    items = (event("dm1", kind="dm", text="private first", at=NOW - timedelta(minutes=2)),
             event("dm2", kind="dm", text="private second", at=NOW - timedelta(minutes=1)))
    run = runtime(events=items, script=[ChatResult(), reply("x_dm_reply", text="private reply"), ChatResult(text="dm-finished")])
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.run(NOW)
    records = transport.sessions["vessel-example-name-x-1000002-dm-2026-12"]["messages"]
    assert [user_text(message) for message in records if message["role"] == "user"] == ["private first", "private second"]
    assert [message["created_at"] for message in records if message["role"] == "user"] == [item.created_at.isoformat() for item in items]
    assert all(message["peer_id"] == "x-1000002-dm" for message in records if message["role"] == "user")
    assert records[2]["parts"][0]["tool_name"] == "x_dm_reply"
    assert records[3]["parts"] == [{"type": "text", "text": "dm-finished"}]
    assert "## Now" not in json.dumps(records) and "## Memory" not in json.dumps(records)


def test_public_routing_uses_adapter_target_spec_and_retains_failure_status(runtime: RuntimeFactory) -> None:
    class CustomAdapter(FakeAdapter):
        def public_tools(self) -> list[ToolSpec]:
            return [ToolSpec("custom_reply", "Reply", writes=True, target_arg="post_id"),
                    ToolSpec("custom_read", "Read", target_arg="post_id"),
                    ToolSpec("custom_post", "Post", writes=True)]

    adapter = CustomAdapter()
    run = runtime(adapter=adapter)
    recorded = [{"role": "assistant", "content": "only-main", "tool_calls": [
        {"id": "reply", "name": "custom_reply", "arguments": {"post_id": "a1"}},
        {"id": "read", "name": "custom_read", "arguments": {"post_id": "a1"}},
        {"id": "post", "name": "custom_post", "arguments": {}},
        {"id": "context", "name": "custom_reply", "arguments": {"post_id": "context-id"}},
        {"id": "invalid-target", "name": "custom_reply", "arguments": {"post_id": []}},
        {"id": "invalid", "name": "custom_reply", "arguments": "invalid-json"}]},
        {"role": "tool", "tool_call_id": "reply", "content": '{"error":true,"data":"denied"}'}]
    items = [replace(event("a1"), ref_id="context-id"), event("a1", platform="other", author="1000003")]
    records = run.engine._captures(Scope("main"), [event_data(item) for item in items], "main-user", recorded)
    public = next(item for item in records if item.platform == "x")
    assert len(public.messages) == 2
    assert public.messages[1]["parts"][0]["tool_name"] == "custom_reply"
    assert public.messages[1]["parts"][0]["tool_status"] == "error"
    other = next(item for item in records if item.platform == "other")
    assert len(other.messages) == 1


@pytest.mark.parametrize("kind", ["main", "public", "dm"])
def test_new_session_sets_and_verifies_both_policies_at_creation(tmp_path: Path, kind: CaptureKind) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    pending = SessionRecord(kind, [{"role": "user", "parts": [{"type": "text", "text": "original"}]}], "x", "1000002")
    writer.sync([pending], NOW)
    identity = session_id(writer.name, pending, NOW, writer.zone)
    body = next(json.loads(call[3]) for call in transport.calls if urlsplit(call[1]).path == "/api/v1/sessions" and call[0] == "POST")
    expected: Json = {"self": {"enabled": False}, "peer": {"enabled": kind != "main"}}
    if kind != "main":
        expected["memory_types"] = ["profile", "preferences", "entities", "events"]
    assert body == {"session_id": identity, "auto_commit_policy": None, "memory_policy": expected}
    assert store.data["ov_sessions_ready"] == [identity]
    assert transport.sessions[identity]["messages"] == pending.messages
    assert not any(call[0] == "PATCH" for call in transport.calls)
    assert not any("commit" in call[1] for call in transport.calls)


@pytest.mark.parametrize("mismatch", ["self", "peer", "types", "missing-policy", "missing-auto", "auto"])
def test_existing_policy_mismatch_drops_all_its_messages_and_continues(tmp_path: Path,
                                                                    caplog: pytest.LogCaptureFixture, mismatch: str) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    bad = SessionRecord("public", [{"role": "user", "parts": [{"type": "text", "text": "bad-session"}]}], "x", "1000002")
    identity = session_id(writer.name, bad, NOW, writer.zone)
    config = {"auto_commit_policy": None, "memory_policy": memory_policy("public")}
    if mismatch in {"self", "peer"}:
        config["memory_policy"][mismatch]["enabled"] = mismatch == "self"
    elif mismatch == "types":
        config["memory_policy"]["memory_types"] = ["profile"]
    elif mismatch == "missing-policy":
        del config["memory_policy"]
    elif mismatch == "missing-auto":
        del config["auto_commit_policy"]
    else:
        config["auto_commit_policy"] = {"messages": 100}
    if mismatch in {"missing-auto", "auto"}:
        transport.policy_sticks = False
    transport.sessions[identity] = {"config": config, "messages": []}
    # Persisted readiness from an older program must not bypass the new check.
    store.data["ov_sessions_ready"] = [identity]
    good = record("good-session")
    good_id = session_id(writer.name, good, NOW, writer.zone)
    transport.sessions[good_id] = {"config": {"auto_commit_policy": None, "memory_policy": memory_policy("main")}, "messages": []}
    original = deepcopy(config.get("memory_policy"))
    writer.sync([bad, good, bad], NOW)
    assert transport.sessions[identity]["messages"] == [] and identity not in store.data["ov_sessions_ready"]
    assert transport.sessions[good_id]["messages"] == good.messages
    assert writer.path.read_bytes() == b"" and "action=capture_session_mismatch" in caplog.text
    assert transport.sessions[identity]["config"].get("memory_policy") == original
    patches = [json.loads(call[3]) for call in transport.calls if call[0] == "PATCH"]
    assert patches and all(body == {"auto_commit_policy": None} for body in patches)


def test_existing_person_policy_ignores_extra_fields_and_type_order(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    item = SessionRecord("dm", [{"role": "assistant", "parts": []}], "x", "1000002")
    identity = session_id(writer.name, item, NOW, writer.zone)
    policy = memory_policy("dm")
    policy.update(memory_types=list(reversed(policy["memory_types"])), working_memory={"enabled": True})
    policy["self"]["extra"] = "ignored"
    transport.sessions[identity] = {"config": {"auto_commit_policy": {"messages": 100}, "memory_policy": policy}, "messages": []}
    writer.sync([item], NOW)
    assert transport.sessions[identity]["messages"] == item.messages and store.data["ov_sessions_ready"] == [identity]
    assert transport.sessions[identity]["config"]["auto_commit_policy"] is None


def test_legacy_queue_without_kind_is_sent_as_main(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    identity = "vessel-example-name-main-2026-11"
    message = {"role": "user", "parts": [{"type": "text", "text": "old-message"}]}
    atomic_write(writer.path, json.dumps({"session_id": identity, "message": message}) + "\n")
    writer.sync([], NOW)
    assert transport.sessions[identity]["messages"] == [message]
    assert transport.sessions[identity]["config"]["memory_policy"]["peer"]["enabled"] is False
    assert writer.path.read_bytes() == b""


def test_network_failure_retains_typed_outbox_and_replays_before_new_data(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    message = event_message(event_data(event(kind="dm", text="original pending")), "dm")
    item = SessionRecord("dm", [message], "x", "1000002")
    identity = session_id(writer.name, item, NOW, writer.zone)
    transport.failures[("GET", "sessions/" + identity)] = 1
    writer.sync([item, record("after-pending")], NOW)
    queued = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
    assert queued[0] == {"session_id": identity, "kind": "dm", "message": message}
    assert not transport.sessions
    writer = capture(transport, StateStore(tmp_path))
    writer.sync([], NOW)
    assert transport.sessions[identity]["messages"] == [message]
    batches = [urlsplit(call[1]).path for call in transport.calls if call[1].endswith("messages/batch")]
    assert batches[0] == f"/api/v1/sessions/{identity}/messages/batch" and len(batches) == 2
    assert writer.path.read_bytes() == b""


@pytest.mark.parametrize("kind", ["mention", "dm"])
def test_group_events_never_create_personal_records(runtime: RuntimeFactory, kind: str) -> None:
    run = runtime(events=(event(kind=kind, group=True, author="1000004"), event("ordinary", author="1000002")))
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    limits = run.engine.run(NOW)
    assert all(record.user_id != "1000004" for record in limits.captures)
    assert not any("1000004" in identity for identity in transport.sessions)
    assert any(record.kind == "main" for record in limits.captures)


def test_unstarted_sessions_do_not_create_records(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(kind="dm"),), provider=FakeProvider(estimate=10))
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    limits = run.engine.run(NOW)
    assert not run.provider.calls and not limits.captures and not transport.sessions


def test_person_ids_clean_characters() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    assert clean_id("Example.Name_X") == "example-name-x"
    person = SessionRecord("public", [], "Example_X", "1000002")
    assert session_id("Example.Name", person, NOW, zone) == "vessel-example-name-example-x-1000002-public-2026-12"
    assert clean_id("Example_X-1000002-public") == "example-x-1000002-public"


def test_same_persons_dm_conversations_share_one_session_separate_from_public(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event("dm1", kind="dm", conversation="first", text="first conversation"),
                          event("dm2", kind="dm", conversation="second", text="second conversation"),
                          event("mention", text="public mention")))
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.run(NOW)
    assert set(transport.sessions) == {"vessel-example-name-main-2026-12",
                                       "vessel-example-name-x-1000002-dm-2026-12",
                                       "vessel-example-name-x-1000002-public-2026-12"}
    dm = transport.sessions["vessel-example-name-x-1000002-dm-2026-12"]["messages"]
    assert [user_text(item) for item in dm if item["role"] == "user"] == ["first conversation", "second conversation"]
    assert "public mention" not in json.dumps(dm)
