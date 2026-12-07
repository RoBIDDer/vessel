"""Dry-run action previews use offline fixtures and leave behavior unchanged."""

from __future__ import annotations

from copy import deepcopy
import json
import logging
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeMemory
from tests.fakes.guards import ExampleGuard
from tests.test_sessions import reply
from vessel import __version__
from vessel.core.dry_run import preview
from vessel.core.isolation import canon
from vessel.core.lifecycle import software_updates
from vessel.core.state import atomic_write
from vessel.memory.cache import CachedMemory
from vessel.types import BackoffSignal, ChatResult, Scope, ToolCall


def log_lines(caplog: pytest.LogCaptureFixture, prefix: str = "action=dry_run_would ") -> list[str]:
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith(prefix)]


def test_main_reply_logs_scope_target_arguments_and_preserves_result(runtime: RuntimeFactory,
                                                                  caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(dry_run=True, events=(event("2000001"),), script=[
        reply("x_reply", text="你好", target_id="2000001"), ChatResult(),
    ])
    limits = run.engine.run(NOW)
    assert log_lines(caplog) == [
        'action=dry_run_would tool=x_reply scope=main target=2000001 args={"target_id": "2000001", "text": "你好"}',
    ]
    assert log_lines(caplog, "action=dry_run_skip resource=platform_action") == [
        "action=dry_run_skip resource=platform_action",
    ]
    record = next(record for record in caplog.records if record.getMessage().startswith("action=dry_run_would "))
    assert record.levelno == logging.INFO
    result = json.loads(run.provider.calls[1][0][-1]["content"])
    assert result == {"data": {"dry_run": True}, "error": False, "target_ids": []}
    assert limits.actions == 1 and limits.sent == 0 and not run.adapter.executed
    assert run.engine.budget.remaining(NOW) == 5
    assert not run.store.data["attempts"] and not run.store.data["completed_actions"]


def test_repeated_writes_each_log_but_resource_skip_is_once(runtime: RuntimeFactory,
                                                         caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    args = {"text": "same example", "target_id": "2000001"}
    run = runtime(dry_run=True, events=(event("2000001"),), script=[
        ChatResult(tool_calls=(ToolCall("first", "x_reply", args), ToolCall("second", "x_reply", args))),
        ChatResult(),
    ])
    limits = run.engine.run(NOW)
    lines = log_lines(caplog)
    assert len(lines) == 2 and lines[0] == lines[1]
    assert len(log_lines(caplog, "action=dry_run_skip resource=platform_action")) == 1
    assert limits.actions == 2 and not run.adapter.executed


def test_long_action_text_is_truncated_and_newlines_are_escaped(runtime: RuntimeFactory,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    text = "示例\n" + "文" * 297
    run = runtime(dry_run=True, events=(event("2000001"),), script=[
        reply("x_reply", target_id="2000001", text=text), ChatResult(),
    ])
    run.engine.run(NOW)
    lines = log_lines(caplog)
    assert len(text) == 300 and len(lines) == 1
    assert json.loads(lines[0].split(" args=", 1)[1]) == {"target_id": "2000001", "text": text[:280] + "…"}
    assert "\n" not in lines[0] and "\r" not in lines[0] and "\\n" in lines[0]


def test_dm_preview_uses_fixed_recipient_and_arguments(runtime: RuntimeFactory,
                                                     caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(dry_run=True, events=(event("3000001", kind="dm", author="1000002", conversation="c1"),),
                  script=[ChatResult(), reply("x_dm_reply", text="private example", recipient_id="1000003",
                                conversation_id="wrong", to="wrong"), ChatResult()])
    run.engine.run(NOW)
    lines = log_lines(caplog)
    assert len(lines) == 1
    header, arguments = lines[0].split(" args=", 1)
    assert header == "action=dry_run_would tool=x_dm_reply scope=dm:x:c1 target=1000002"
    assert json.loads(arguments) == {"text": "private example", "recipient_id": "1000002", "conversation_id": "c1"}
    assert "wrong" not in lines[0] and "1000003" not in lines[0] and not run.adapter.executed


def test_post_without_target_logs_dash(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(dry_run=True, script=[reply("x_post", text="public example"), ChatResult()])
    run.engine.run(NOW)
    assert log_lines(caplog) == [
        'action=dry_run_would tool=x_post scope=main target=- args={"text": "public example"}',
    ]


@pytest.mark.parametrize("reason", ["guard", "missing_target", "stopped_target", "completed_action"])
def test_rejected_or_previously_handled_actions_do_not_log(runtime: RuntimeFactory,
                                                         caplog: pytest.LogCaptureFixture, reason: str) -> None:
    caplog.set_level(logging.INFO)
    arguments = {"text": "blocked-example" if reason == "guard" else "example",
                 "target_id": "2000009" if reason == "missing_target" else "2000001"}
    call = ToolCall("call1", "x_reply", arguments)
    run = runtime(dry_run=True, events=(event("2000001"),), guards=[ExampleGuard()],
                  script=[ChatResult(tool_calls=(call,)), ChatResult()])
    if reason == "stopped_target":
        run.engine.backoff.apply(BackoffSignal("permanent", "2000001"), "x", NOW)
    if reason == "completed_action":
        key = run.engine.sessions._fingerprint(call, Scope("main"))
        run.store.data["completed_actions"][key] = {
            "events": [json.dumps(["x", "2000001"], separators=(",", ":"))],
            "round": "previous", "result": {"ok": True}, "error": False,
        }
    limits = run.engine.run(NOW)
    assert not log_lines(caplog)
    assert not log_lines(caplog, "action=dry_run_skip resource=platform_action")
    assert limits.actions == 0 and not run.adapter.executed
    result = json.loads(run.provider.calls[1][0][-1]["content"])
    assert result["error"] is (reason != "completed_action")


def test_read_tool_does_not_log_action_preview(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(dry_run=True, script=[reply("x_timeline"), ChatResult()])
    run.engine.run(NOW)
    assert [call.name for call, _ in run.adapter.executed] == ["x_timeline"]
    assert not log_lines(caplog)
    assert not log_lines(caplog, "action=dry_run_skip resource=platform_action")


def test_live_write_does_not_log_preview(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(events=(event("2000001"),), script=[
        reply("x_reply", target_id="2000001", text="example"), ChatResult(),
    ])
    run.engine.run(NOW)
    assert [call.name for call, _ in run.adapter.executed] == ["x_reply"]
    assert not log_lines(caplog)


@pytest.mark.parametrize("dry_run", [True, False])
def test_cache_write_logs_canonical_path_length_and_preview(tmp_path: Path, caplog: pytest.LogCaptureFixture,
                                                          dry_run: bool) -> None:
    caplog.set_level(logging.INFO)
    backend = FakeMemory()
    memory = CachedMemory(backend, tmp_path, dry_run=dry_run)
    path = "public/example.md"
    text = "示例\n" + "文" * 397
    assert memory.write(path, text) is (not dry_run)
    lines = log_lines(caplog)
    assert len(text) == 400
    if dry_run:
        assert lines == [f"action=dry_run_would tool=memory_write path={canon(path)} chars=400 text=" +
                         json.dumps(text[:280] + "…", ensure_ascii=False)]
        assert "\n" not in lines[0] and "\\n" in lines[0]
        assert log_lines(caplog, "action=dry_run_skip resource=memory") == ["action=dry_run_skip resource=memory"]
        assert not memory.contents and not memory.dirty and not memory.path.exists()
    else:
        assert not lines
        assert memory.contents == {path: text} and memory.dirty == [path]
    assert not backend.writes


def test_memory_tool_writes_log_each_call_once_without_resource_duplicates(runtime: RuntimeFactory,
                                                                         caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(dry_run=True, script=[
        reply("memory_write", path="public/example.md", text="first"),
        reply("memory_write", path="public/example.md", text="second"), ChatResult(),
    ])
    run.engine.run(NOW)
    assert log_lines(caplog) == [
        'action=dry_run_would tool=memory_write path=public/example.md chars=5 text="first"',
        'action=dry_run_would tool=memory_write path=public/example.md chars=6 text="second"',
    ]
    assert len(log_lines(caplog, "action=dry_run_skip resource=memory")) == 1
    results = [json.loads(message["content"]) for message in run.provider.calls[-1][0] if message["role"] == "tool"]
    assert [result["data"] for result in results] == [{"saved": False}, {"saved": False}]
    assert not run.backend.writes and not run.memory.contents and not run.memory.dirty


def test_invalid_memory_path_does_not_log_preview(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    memory = CachedMemory(FakeMemory(), tmp_path, dry_run=True)
    with pytest.raises(ValueError):
        memory.write("public/../private/example.md", "example")
    assert not log_lines(caplog) and not log_lines(caplog, "action=dry_run_skip resource=memory")


def test_preview_recurses_without_mutating_or_changing_scalar_types() -> None:
    text = "文" * 281
    value = {"z": [text, {"nested": [text, 7, 1.5, True, False, None]}], "a": "short"}
    original = deepcopy(value)
    encoded = preview(value)
    assert encoded.startswith('{"a": "short", "z": ')
    assert json.loads(encoded) == {
        "a": "short", "z": ["文" * 280 + "…", {"nested": ["文" * 280 + "…", 7, 1.5, True, False, None]}],
    }
    assert value == original


@pytest.mark.parametrize("text", ["", "short", "文" * 280, "文" * 281, '{invalid\n"text": ' + "文" * 300])
def test_preview_handles_string_arguments_and_boundary(text: str) -> None:
    encoded = preview(text)
    expected = text[:280] + "…" if len(text) > 280 else text
    assert encoded == json.dumps(expected, ensure_ascii=False, sort_keys=True)
    assert json.loads(encoded) == expected and "\n" not in encoded


def test_preview_accepts_custom_limit() -> None:
    assert json.loads(preview({"items": ["abc", "abcd"]}, limit=3)) == {"items": ["abc", "abc…"]}


def test_version_without_update_entry_has_no_empty_back_online_notice(runtime: RuntimeFactory, tmp_path: Path) -> None:
    updates = "# Updates\n\n## 0.4.1\nPreviously delivered note.\n"
    assert software_updates(updates, "0.4.1", __version__) == []
    run = runtime()
    update_path = tmp_path / "updates.md"
    atomic_write(update_path, updates)
    run.engine.lifecycle.updates_path = update_path
    run.store.data.update(seen_version="0.4.1", tool_baseline=run.engine.lifecycle.baseline)
    assert run.engine.lifecycle.notice({}) == ""
    run.engine.run(NOW)
    prompt = run.provider.calls[0][0][1]["content"]
    assert "## Back online" not in prompt and "### Software updates" not in prompt
    assert run.store.data["seen_version"] == __version__
