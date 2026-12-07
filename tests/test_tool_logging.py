"""One concise result log per tool, including early rejections and dry-run."""

from __future__ import annotations

import logging

import pytest

from tests.conftest import NOW, ROOT, RuntimeFactory
from tests.fakes import FakeAdapter
from vessel.core.session import Limits
from vessel.types import BackoffSignal, ChatResult, GuardDecision, Scope, ToolCall


def tool_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    records = [record for record in caplog.records if record.getMessage().startswith("action=tool ")]
    assert all(record.levelno == logging.INFO for record in records)
    return [record.getMessage() for record in records]


@pytest.mark.parametrize("kind", ["main", "dm"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_successful_tools_log_once_each_without_results_or_arguments(runtime: RuntimeFactory,
                                                                  caplog: pytest.LogCaptureFixture,
                                                                  kind: str, dry_run: bool) -> None:
    caplog.set_level(logging.INFO)
    name = "x_post" if kind == "main" else "x_dm_reply"
    call = ToolCall("send", name, {"text": "private-body-marker", "extra": "argument-marker"})
    run = runtime(dry_run=dry_run, script=[ChatResult(tool_calls=(call,)),
        ChatResult(tool_calls=(ToolCall("done", "do_nothing"),))])
    scope = Scope(kind, "x", "conversation-marker", "1000002")
    result = run.engine.sessions.run(scope, "system", "inbound-body-marker", [], NOW, Limits(), [])
    assert result.completed
    assert tool_lines(caplog) == [f"action=tool name={name} scope={kind} ok=true",
                                  f"action=tool name=do_nothing scope={kind} ok=true"]
    assert len(run.adapter.executed) == (0 if dry_run else 1)
    # Existing dry-run previews have their own contract; result lines never include inputs.
    lines = "\n".join(tool_lines(caplog))
    assert all(marker not in lines for marker in
               ("private-body-marker", "inbound-body-marker", "argument-marker", "conversation-marker", "text", "extra"))


@pytest.mark.parametrize("reason,error", [
    ("images", "Unknown drawing ID or name: [redacted]. You have no drawings yet"),
    ("length", "X Chat text is too long (maximum 11000 UTF-8 bytes)"),
    ("stopped", "Target is stopped permanently"),
    ("target", "Target is not present in this round's context"),
    ("reconcile", "Session has an outbound attempt requiring reconciliation"),
    ("arguments", "Tool arguments must be a JSON object"),
    ("core", "Invalid arguments or access denied"),
])
def test_preflight_failures_log_the_tool_result_without_execution(runtime: RuntimeFactory,
                                                                caplog: pytest.LogCaptureFixture,
                                                                reason: str, error: str) -> None:
    caplog.set_level(logging.INFO)
    scope = Scope("dm", "x", "conversation-marker", "1000002") if reason == "length" else Scope("main")
    scope.targets.add(("x", "2000001"))
    name = "x_dm_reply" if reason == "length" else "x_reply"
    arguments = {"text": "private-body-marker", "target_id": "2000001", "extra": "argument-marker"}
    if reason == "images":
        arguments["images"] = ["missing-drawing-marker"]
    if reason == "length":
        arguments["text"] = "private-body-marker" * 1000
    if reason == "target":
        arguments["target_id"] = "2000009"
    if reason == "core":
        name, arguments = "memory_read", {}
    call = ToolCall("call", name, [] if reason == "arguments" else arguments)
    run = runtime(adapter=FakeAdapter(write_price=0),
                  script=[ChatResult(tool_calls=(call,)), ChatResult()])
    if reason == "stopped":
        run.engine.backoff.apply(BackoffSignal("permanent", "2000001"), "x", NOW)
    if reason == "reconcile":
        # The session starts before a pending attempt becomes visible to the tool guard.
        run.provider.before_chat = lambda: run.store.data["attempts"].update({"pending": {"scope": scope.key}})
    run.engine.sessions.run(scope, "system", "inbound-body-marker", [], NOW, Limits(), [])
    assert tool_lines(caplog) == [f"action=tool name={name} scope={scope.kind} ok=false error={error}"]
    assert not run.adapter.executed
    assert all(marker not in caplog.text for marker in
               ("private-body-marker", "inbound-body-marker", "argument-marker", "missing-drawing-marker"))


@pytest.mark.parametrize("kind", ["main", "dm"])
def test_platform_error_logs_label_without_exception_or_vendor_body(runtime: RuntimeFactory,
                                                                  caplog: pytest.LogCaptureFixture, kind: str) -> None:
    caplog.set_level(logging.INFO)
    adapter = FakeAdapter(results=[OSError("secret-exception-marker")],
        signal=BackoffSignal("none", status=400, says="vendor-body-marker private-body-marker secret-key-marker"))
    name = "x_post" if kind == "main" else "x_dm_reply"
    run = runtime(adapter=adapter, script=[ChatResult(tool_calls=(ToolCall("send", name,
        {"text": "private-body-marker", "extra": "argument-marker"}),)), ChatResult()])
    run.engine.sessions.run(Scope(kind, "x", "conversation-marker", "1000002"),
                            "system", "inbound-body-marker", [], NOW, Limits(), [])
    assert tool_lines(caplog) == [f"action=tool name={name} scope={kind} ok=false error=rejected"]
    assert len(adapter.executed) == 1
    assert all(marker not in caplog.text for marker in ("vendor-body-marker", "private-body-marker", "secret-key-marker",
                                                      "secret-exception-marker", "argument-marker", "inbound-body-marker"))


def test_error_text_is_single_line_redacts_echoed_inputs_and_truncates_at_200(runtime: RuntimeFactory,
                                                                          caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    reason = "Rejected\n\rprivate-body-marker\targument-marker\u2028" + "长" * 250

    class RejectingGuard:
        def check(self, text: str, action: str, platform: str, target: str | None) -> GuardDecision:
            return GuardDecision(False, reason)

    run = runtime(guards=[RejectingGuard()], script=[ChatResult(tool_calls=(ToolCall("send", "x_post",
        {"text": "private-body-marker", "extra": {"nested": ["argument-marker"]}}),)), ChatResult()])
    run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, Limits(), [])
    error = ("Rejected [redacted] [redacted] " + "长" * 250)[:200]
    assert tool_lines(caplog) == ["action=tool name=x_post scope=main ok=false error=" + error]
    assert len(error) == 200 and not run.adapter.executed
    assert "private-body-marker" not in caplog.text and "argument-marker" not in caplog.text


def test_update_082_precedes_preserved_hotfix() -> None:
    updates = (ROOT / "UPDATES.md").read_text(encoding="utf-8")
    expected = ("Private replies with images failed to upload since 0.8.0; that is fixed. "
                "Reading private messages now costs less.")
    assert updates.split("## 0.8.2\n\n", 1)[1].split("## ", 1)[0] == expected + "\n\n"
    assert updates.index("## 0.8.2") < updates.index("## 0.8.1") < updates.index("## 0.8.0")
