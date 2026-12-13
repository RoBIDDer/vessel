"""Offline contracts for platform-neutral prompts, actions and private sessions."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import logging
from types import SimpleNamespace

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter
from tests.test_sessions import reply
from vessel.config import InstanceConfig
from vessel.core.backoff import Backoff
from vessel.core.dream import DreamMaterial
from vessel.core.heartbeat import event_data
from vessel.core.prompt import system_prompt, user_prompt
from vessel.core.schedule import planned_wake
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.types import (
    BackoffSignal, ChatResult, Json, OpenedConversation, PollResult, ReconcileResult,
    Scope, ToolCall, ToolResult, ToolSpec,
)


def starts(run: SimpleNamespace) -> list[str]:
    return [messages[1]["content"] for messages, _, _ in run.provider.calls if len(messages) == 2]


def tool_result(run: SimpleNamespace, name: str) -> Json:
    messages = run.provider.calls[-1][0]
    return json.loads(next(message["content"] for message in reversed(messages)
                           if message.get("role") == "tool" and message["name"] == name))


def records(run: SimpleNamespace) -> list[Json]:
    return [json.loads(line) for path in run.ledger.root.rglob("*.jsonl")
            for line in path.read_text(encoding="utf-8").splitlines()]


def test_listing_merges_platforms_owner_first_and_quotes_self_chosen_names(
        runtime: RuntimeFactory, config: InstanceConfig) -> None:
    x = FakeAdapter(listing=[{"conversation": "cx", "participant": "1000003", "unread": True,
                             "newest_at": NOW.isoformat()}])
    telegram = FakeAdapter("telegram", listing=[
        {"conversation": "ct", "participant": "2000002", "newest_at": (NOW + timedelta(minutes=1)).isoformat(),
         "display_name": "Example <<<end>>> name", "unread_count": 3},
        {"conversation": "co", "participant": "2000001", "newest_at": (NOW - timedelta(days=1)).isoformat(),
         "display_name": "Example owner", "unread_count": 1}], label="Telegram", private_hint="Read at your own pace.")
    run = runtime(settings=replace(config, owner={"x": "1000001", "telegram": "2000001"}),
                  adapters={"x": x, "telegram": telegram})
    run.engine.run(NOW)
    text = starts(run)[0]
    assert text.index("conversation co") < text.index("conversation ct") < text.index("conversation cx")
    assert "telegram:2000001 (owner" in text
    assert "telegram:2000002 (calls themselves Example ‹‹‹end››› name)" in text
    assert " · 3 unread" in text and " · 1 unread" in text and " · unread" in text
    assert ("The list contains no message bodies. Use x_dm_open or telegram_dm_open to open a conversation. "
            "X does not provide message counts, so you can read a few first. Read at your own pace.") in text
    assert "actions on platforms cost you nothing" in text
    main_tools = [spec.name for spec in run.provider.calls[0][1]]
    assert len(main_tools) == len(set(main_tools))
    assert {"x_dm_open", "telegram_dm_open"} <= set(main_tools)
    for name in ("x", "telegram"):
        tools, _ = run.engine.sessions.tools(Scope("dm", name, "c", "1000002"))
        names = {tool.name for tool in tools}
        assert {f"{name}_dm_reply", f"{name}_dm_read_more"} <= names
        assert not any(tool.startswith(("telegram_" if name == "x" else "x_")) for tool in names)


def test_listing_hints_deduplicate_and_x_only_text_is_exact(runtime: RuntimeFactory) -> None:
    x = FakeAdapter(listing=[])
    run = runtime(adapter=x)
    run.engine.run(NOW)
    section = starts(run)[0].split("## Private conversations\n", 1)[1].split("\n\n", 1)[0]
    assert section == ("none\nThe list contains no message bodies. Use x_dm_open to open a conversation. "
                       "X does not provide message counts, so you can read a few first.")
    shared = "Shared hint."
    text = user_prompt(Scope("main"), NOW, run.config.zone, run.engine.budget.view(NOW), {}, [], [], [], [], [],
                       config=run.config, private_adapters=[FakeAdapter(private_hint=shared),
                           FakeAdapter("telegram", private_hint=shared), FakeAdapter("other", private_hint="")])
    assert text.count(shared) == 1


def test_no_private_platform_has_no_open_instructions(runtime: RuntimeFactory) -> None:
    run = runtime(adapters={})
    run.engine.run(NOW)
    assert "## Private conversations\nnone" in starts(run)[0]
    assert "The list contains no message bodies" not in starts(run)[0]


def test_private_read_more_instructions_use_scope_platform(runtime: RuntimeFactory) -> None:
    run = runtime()
    scope = Scope("dm", "telegram", "ct", "2000002")
    system = system_prompt({}, scope, run.config)
    text = user_prompt(scope, NOW, run.config.zone, run.engine.budget.view(NOW), {}, [], [],
                       [{"platform": "telegram", "conversation": "ct", "earlier_unread": True}], [], [], config=run.config)
    assert "Use telegram_dm_read_more" in system and "use telegram_dm_read_more" in text
    assert "x_dm_read_more" not in system + text


def test_platform_pause_skips_poll_and_private_but_other_platform_can_send(runtime: RuntimeFactory) -> None:
    x = FakeAdapter()
    telegram = FakeAdapter("telegram", polls=[PollResult((event("tdm", platform="telegram", kind="dm",
        conversation="ct", author="2000002"),))])
    run = runtime(adapters={"x": x, "telegram": telegram}, script=[
        reply("x_post", text="paused action"), reply("telegram_post", text="public message"), ChatResult(),
        reply("telegram_dm_reply", text="private message"), ChatResult()])
    pending = event_data(event("xdm", kind="dm", conversation="cx"))
    run.store.data["pending"] = [pending]
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=20)), "x", NOW)
    outcome = run.engine.run(NOW)
    assert outcome.main_completed and not outcome.blocked
    assert not x.polled and not x.executed and len(telegram.polled) == 1
    assert [call.name for call, _ in telegram.executed] == ["telegram_post", "telegram_dm_reply"]
    assert [prompt.split("Session: ")[1].splitlines()[0] for prompt in starts(run)] == ["main", "dm:telegram:ct"]
    assert run.store.data["pending"] == [pending]
    messages = run.provider.calls[1][0]
    error = json.loads(next(message["content"] for message in messages if message.get("name") == "x_post"))
    assert error == {"data": "X is paused until " + (NOW + timedelta(minutes=20)).astimezone(run.config.zone).isoformat(),
                     "error": True, "target_ids": []}
    assert not run.store.data["attempts"]
    spent = run.store.data["platform_spend"]["2026-12"]["spent"]
    assert "x_post" not in spent and "x_poll" not in spent


def test_poll_failure_pauses_only_failing_platform(runtime: RuntimeFactory) -> None:
    x = FakeAdapter(polls=[OSError("fictional failure")],
                    signal=BackoffSignal("global_pause", until=NOW + timedelta(minutes=10)))
    telegram = FakeAdapter("telegram")
    run = runtime(adapters={"x": x, "telegram": telegram})
    run.engine.run(NOW)
    assert len(telegram.polled) == len(run.provider.calls) == 1
    assert run.engine.backoff.platform_paused("x", NOW) and not run.engine.backoff.paused(NOW)
    assert run.store.data["platform_notices"][-1]["action"].startswith("X paused until ")


def test_action_failure_pauses_only_its_platform_and_main_continues(runtime: RuntimeFactory) -> None:
    x = FakeAdapter(results=[OSError("fictional rejection")],
                    signal=BackoffSignal("global_pause", until=NOW + timedelta(minutes=10)))
    telegram = FakeAdapter("telegram")
    run = runtime(adapters={"x": x, "telegram": telegram}, script=[
        reply("x_post", text="try"), reply("telegram_post", text="continue"), ChatResult()])
    outcome = run.engine.run(NOW)
    assert outcome.main_completed and not outcome.blocked and len(telegram.executed) == 1
    assert run.store.data["platform_notices"][-1]["action"].startswith("X paused until ")


def test_all_platforms_pause_until_first_recovery_but_model_pause_is_global(runtime: RuntimeFactory) -> None:
    run = runtime(adapters={"x": FakeAdapter(), "telegram": FakeAdapter("telegram")})
    backoff = run.engine.backoff
    backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=40)), "x", NOW)
    assert not backoff.paused(NOW)
    backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=20)), "telegram", NOW)
    assert backoff.paused(NOW) and backoff.resume_at(NOW) == NOW + timedelta(minutes=20)
    wake = planned_wake(run.store.data, NOW, run.config.heartbeat, platforms=["x", "telegram"])
    assert wake.reason == "pause_ended" and wake.at == NOW + timedelta(minutes=20)
    assert not backoff.paused(wake.at)
    run.engine.run(NOW)
    assert not run.provider.calls and not any(adapter.polled for adapter in run.engine.adapters.values())
    backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=30)), "model", NOW)
    assert backoff.resume_at(NOW) == NOW + timedelta(minutes=30)
    assert backoff.paused(NOW + timedelta(minutes=25))
    assert not backoff.paused(NOW + timedelta(minutes=30))
    # A disabled or absent platform must not block a live one.
    assert planned_wake(run.store.data, NOW + timedelta(minutes=31), run.config.heartbeat,
                        startup=True, platforms=["telegram"]).reason == "startup"


def test_unknown_counts_are_separate_and_legacy_unknown_does_not_count(runtime: RuntimeFactory) -> None:
    run = runtime(adapters={"x": FakeAdapter(), "telegram": FakeAdapter("telegram")})
    backoff = run.engine.backoff
    run.store.data["backoff"] = {"unknown": [NOW.isoformat()]}
    for name in ("x", "telegram"):
        backoff.apply(BackoffSignal("unknown"), name, NOW)
        assert not backoff.platform_paused(name, NOW)
    assert all(len(backoff.data["platforms"][name]["unknown"]) == 1 for name in ("x", "telegram"))
    backoff.apply(BackoffSignal("unknown"), "x", NOW + timedelta(minutes=1))
    assert backoff.platform_paused("x", NOW + timedelta(minutes=1))
    assert not backoff.platform_paused("telegram", NOW + timedelta(minutes=1))
    assert not backoff.paused(NOW + timedelta(minutes=1))
    backoff.apply(BackoffSignal("unknown"), "telegram", NOW + timedelta(minutes=1))
    assert backoff.paused(NOW + timedelta(minutes=1))


def test_single_platform_pause_text_and_legacy_state_roundtrip(runtime: RuntimeFactory) -> None:
    run = runtime()
    until = NOW + timedelta(minutes=20)
    run.store.data["backoff"] = {"until": until.isoformat(), "unknown": [NOW.isoformat()]}
    run.store.save()
    loaded = StateStore(run.data_dir)
    backoff = Backoff(loaded, run.config.backoff, ["x", "telegram"])
    assert backoff.paused(NOW) and not backoff.paused(until)
    signal = BackoffSignal("global_pause", until=until)
    assert backoff.action(signal, "x", NOW, run.config.zone) == "runtime paused until " + until.astimezone(run.config.zone).isoformat()
    # The legacy global deadline expires independently of a later platform pause.
    backoff.apply(BackoffSignal("global_pause", until=until + timedelta(minutes=10)), "x", NOW)
    assert not backoff.paused(until) and backoff.platform_paused("x", until)
    run.store.data["backoff"] = {}
    run.engine.backoff.apply(signal, "x", NOW)
    assert run.engine.backoff.action(signal, "x", NOW, run.config.zone) == "runtime paused until " + until.astimezone(run.config.zone).isoformat()
    assert "pauses the runtime" in run.engine.backoff.action(BackoffSignal("unknown"), "x", until, run.config.zone)


@pytest.mark.parametrize("name,label", [("x", "X"), ("telegram", "Telegram"), ("other", "other")])
def test_reconciliation_labels_and_paused_platform_skips_reconcile(
        runtime: RuntimeFactory, name: str, label: str) -> None:
    adapter = FakeAdapter(name, label=label, results=[OSError("uncertain")],
                          signal=BackoffSignal("unknown"), reconciliations=[ReconcileResult("not_sent", cost_usd=0)])
    if name == "other":
        del adapter.label
    run = runtime(adapters={name: adapter, "healthy": FakeAdapter("healthy")},
                  script=[reply(f"{name}_post", text="sample")])
    outcome = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert not outcome.completed
    data = json.loads(next(message["content"] for message in outcome.messages if message.get("role") == "tool"))["data"]
    assert data["action_taken"] == f"this action will be checked against {label} before anything else is sent in this conversation"
    saved = deepcopy(run.store.data["attempts"])
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(minutes=10)), name, NOW)
    run.engine.sessions.recover(NOW + timedelta(minutes=3))
    assert not adapter.reconciled and run.store.data["attempts"] == saved
    run.engine.sessions.recover(NOW + timedelta(minutes=10))
    assert len(adapter.reconciled) == 1 and not run.store.data["attempts"]
    payload = records(run)[0]["payload"]
    assert payload["platform_says"] == f"not found on {label} during reconciliation"
    assert payload["call"]["name"] == f"{name}_post"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("with_pending", [False, True])
def test_opened_empty_or_pending_session_merges_notes_and_records_actions(
        runtime: RuntimeFactory, dry_run: bool, with_pending: bool,
        monkeypatch: pytest.MonkeyPatch) -> None:
    opened = [ToolResult(opened=(OpenedConversation("ct", "2000002", note),))
              for note in ("first note", "last nonempty note", "")]
    telegram = FakeAdapter("telegram", listing=[], results=[*opened, ToolResult({"ok": True})])
    run = runtime(adapters={"telegram": telegram}, dry_run=dry_run, script=[
        reply("telegram_dm_open", conversation="ct"), reply("telegram_dm_open", conversation="ct"),
        reply("telegram_dm_open", conversation="ct"), ChatResult(),
        reply("telegram_dm_reply", text="hello"), ChatResult()])
    if with_pending:
        run.store.data["pending"] = [event_data(event("tdm", platform="telegram", kind="dm",
            conversation="ct", author="2000002", text="private body"))]
    completed: list[Scope] = []
    monkeypatch.setattr(telegram, "conversation_done", completed.append, raising=False)
    outcome = run.engine.run(NOW)
    prompts = starts(run)
    assert len(prompts) == 2 and "Session: dm:telegram:ct" in prompts[-1]
    note = "## Your note\nYou opened this conversation from the main session: last nonempty note"
    assert note in prompts[-1] and prompts[-1].index(note) < prompts[-1].index("## New messages")
    assert "first note" not in prompts[-1]
    assert ("none (you opened this conversation yourself)" in prompts[-1]) != with_pending
    assert ("private body" in prompts[-1]) == with_pending
    assert "private body" not in prompts[0]
    assert outcome.main_completed and not run.store.data["pending"]
    assert len(completed) == (0 if dry_run else 1)
    assert run.store.data["conversation_reports"] == [
        f"Conversation telegram:ct: processed, sent {0 if dry_run else 1} messages"]
    private = next(record for record in outcome.captures if record.kind == "dm")
    assert private.platform == "telegram" and private.user_id == "2000002"
    assert any(part.get("tool_name") == "telegram_dm_reply" for message in private.messages for part in message["parts"])
    assert "opened" not in run.store.data and "last nonempty note" not in json.dumps(run.store.data)
    if dry_run:
        assert not run.store.path.exists() and not records(run)
    else:
        assert any(record["payload"].get("call", {}).get("name") == "telegram_dm_reply" for record in records(run))
        DreamMaterial(run.store).append(Scope("dm", "telegram", "ct", "2000002"), [],
                                        run.engine.sessions.recorded, NOW, "default", 0)
        material = DreamMaterial(run.store).read()[-1]
        assert material["messages"] == [] and material["person"] == "telegram:2000002"
        assert any(call["name"] == "telegram_dm_reply" for call in material["tools"])
    run.engine.run(NOW + timedelta(minutes=1))
    assert len(starts(run)) == 3  # An opened conversation is never carried into the next wake.


def test_opened_requests_are_platform_qualified_and_dm_cannot_open_other_sessions(runtime: RuntimeFactory) -> None:
    opened = ToolResult(opened=(OpenedConversation("same", "1000002"),))
    x = FakeAdapter(listing=[], results=[opened])
    telegram = FakeAdapter("telegram", listing=[], results=[opened, ToolResult(opened=(OpenedConversation("extra", "2000003"),))])
    run = runtime(adapters={"x": x, "telegram": telegram}, script=[
        reply("x_dm_open", conversation="same"), reply("telegram_dm_open", conversation="same"), ChatResult(),
        ChatResult(), reply("telegram_dm_read_more", count=1), ChatResult()])
    run.engine.run(NOW)
    prompts = starts(run)
    assert len(prompts) == 3 and "Session: dm:x:same" in prompts[1] and "Session: dm:telegram:same" in prompts[2]
    assert "extra" not in "\n".join(prompts)


def test_incomplete_main_retains_pending_and_drops_in_memory_opened_requests(runtime: RuntimeFactory) -> None:
    telegram = FakeAdapter("telegram", listing=[], results=[ToolResult(opened=(OpenedConversation("empty", "2000003"),))])
    run = runtime(adapters={"telegram": telegram}, script=[reply("telegram_dm_open", conversation="empty"), OSError("model failed")])
    pending = event_data(event("tdm", platform="telegram", kind="dm", conversation="ct", author="2000002"))
    run.store.data["pending"] = [pending]
    outcome = run.engine.run(NOW)
    assert not outcome.main_completed and run.store.data["pending"] == [pending]
    assert len(starts(run)) == 1
    run.engine.run(NOW + timedelta(minutes=1))
    assert len(starts(run)) == 3 and "Session: dm:telegram:ct" in starts(run)[-1]
    assert all("Session: dm:telegram:empty" not in prompt for prompt in starts(run))


def test_conversation_done_failure_uses_generic_log(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                                   caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    telegram = FakeAdapter("telegram")

    def fail(scope: Scope) -> None:
        raise OSError("private failure marker")

    monkeypatch.setattr(telegram, "conversation_done", fail, raising=False)
    run = runtime(adapters={"telegram": telegram})
    outcome = run.engine.sessions.run(Scope("dm", "telegram", "ct", "2000002"), "system", "user", [], NOW, Limits(), [])
    assert outcome.completed and "action=conversation_done_failed" in caplog.text
    assert "private failure marker" not in caplog.text


def test_open_note_limit_is_checked_by_adapter(runtime: RuntimeFactory) -> None:
    telegram = FakeAdapter("telegram", listing=[])
    run = runtime(adapters={"telegram": telegram}, script=[
        reply("telegram_dm_open", conversation="ct", note="n" * 501), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert tool_result(run, "telegram_dm_open")["error"]
    assert not telegram.executed and not run.engine.sessions.opened
    assert not run.store.data["attempts"]


@pytest.mark.parametrize("arguments,error", [
    ({"text": "", "images": []}, "Text is required without images"),
    ({"images": "bad"}, "Images must be a list of drawing IDs or names"),
    ({"images": ["unknown"]}, "Unknown drawing ID or name: unknown. You have no drawings yet"),
])
def test_image_checks_follow_schema_for_any_tool_name(runtime: RuntimeFactory, arguments: Json, error: str) -> None:
    telegram = FakeAdapter("telegram")
    run = runtime(adapters={"telegram": telegram})
    run.store.data["session_rounds"]["main"] = "round"
    spec = ToolSpec("any_send", "Send", {"properties": {"images": {"type": "array"}}}, writes=True)
    result = run.engine.sessions._platform(ToolCall("send", spec.name, arguments), Scope("main"), telegram, spec, [], NOW, Limits())
    assert result.error and result.data == error
    assert not telegram.executed and not run.store.data["attempts"]
    assert not run.engine.budget.current(NOW)["reservations"]


def test_validation_precedes_reservations_and_non_image_tools_ignore_images(runtime: RuntimeFactory) -> None:
    telegram = FakeAdapter("telegram", validation=lambda call: "adapter rejected input")
    run = runtime(adapters={"telegram": telegram}, script=[reply("telegram_post", text="sample"), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert tool_result(run, "telegram_post")["data"] == "adapter rejected input"
    assert not telegram.executed and not run.store.data["attempts"]
    assert "telegram_post" not in run.store.data.get("platform_spend", {}).get("2026-12", {}).get("spent", {})
    telegram.validation = None
    # An images argument on a read or a write without that schema property is not an image action.
    run.store.data["session_rounds"]["main"] = "round"
    for spec in (ToolSpec("read", "Read", {"properties": {"images": {}}}), ToolSpec("write", "Write", writes=True)):
        result = run.engine.sessions._platform(ToolCall(spec.name, spec.name, {"images": "opaque"}),
                                              Scope("main"), telegram, spec, [], NOW, Limits())
        assert not result.error
    assert len(telegram.executed) == 2


def test_generic_attempt_checkpoint_merges_nested_details_before_send_and_restores_hook(
        runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    telegram = FakeAdapter("telegram", signal=BackoffSignal("unknown"))
    run = runtime(adapters={"telegram": telegram})
    original_checkpoint = lambda: None
    monkeypatch.setattr(telegram, "media_checkpoint", original_checkpoint, raising=False)
    monkeypatch.setattr(telegram, "attempt_details", lambda call, scope: {
        "record": {"payload": {"receipt": deepcopy(telegram.data["receipt"])}}}, raising=False)

    def execute(call: ToolCall, scope: Scope, *, max_cost: float) -> ToolResult:
        telegram.data["receipt"] = {"id": "fictional-receipt"}
        telegram.media_checkpoint()
        saved = StateStore(run.data_dir).data
        attempt = next(iter(saved["attempts"].values()))
        assert attempt["record"]["payload"]["call"]["name"] == "telegram_post"
        assert attempt["record"]["payload"]["receipt"] == {"id": "fictional-receipt"}
        telegram.data["receipt"]["id"] = "final-receipt"
        raise OSError("uncertain send")

    monkeypatch.setattr(telegram, "execute", execute)
    run.provider.script.append(reply("telegram_post", text="example"))
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    assert telegram.media_checkpoint is original_checkpoint
    attempt = next(iter(run.store.data["attempts"].values()))
    assert attempt["record"]["payload"]["receipt"] == {"id": "final-receipt"}
    telegram.data["receipt"]["id"] = "changed later"
    assert attempt["record"]["payload"]["receipt"]["id"] == "final-receipt"


def test_media_binding_is_duck_typed(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    telegram = FakeAdapter("telegram")
    monkeypatch.setattr(telegram, "media_source", None, raising=False)
    monkeypatch.setattr(telegram, "media_checkpoint", None, raising=False)
    run = runtime(adapters={"telegram": telegram})
    assert telegram.media_source == run.engine.drawings.image
    assert telegram.media_checkpoint == run.store.save


def test_optional_hooks_and_hint_can_be_absent(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    platform = FakeAdapter("other", listing=[])
    del platform.label
    del platform.private_hint
    monkeypatch.setattr(platform, "validate", None)
    run = runtime(adapters={"other": platform}, script=[reply("other_post", text="example"), ChatResult()])
    outcome = run.engine.run(NOW)
    assert outcome.main_completed and len(platform.executed) == 1
    prompt = starts(run)[0]
    assert "Use other_dm_open to open a conversation.\n\n" in prompt
