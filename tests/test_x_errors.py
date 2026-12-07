from __future__ import annotations

from datetime import timedelta
import json
import logging
from pathlib import Path
import re

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import ACCESS, REFRESH, SECRET, adapter
from tests.test_sessions import reply
from vessel.adapters.x.client import XError
from vessel.core.history import recent_history
from vessel.core.prompt import platform_quoted, user_prompt
from vessel.fakes import FakeAdapter
from vessel.types import BackoffSignal, Json, Scope


@pytest.mark.parametrize("status,says,target,kind,outcome", [
    (429, "slow down", "2000001", "global_pause", "not_sent"),
    (402, "pay", None, "global_pause", "not_sent"),
    (403, "UsageCap reached", None, "global_pause", "not_sent"),
    (403, "CREDIT exhausted", None, "global_pause", "not_sent"),
    (400, "payment required", None, "global_pause", "not_sent"),
    (401, "unauthorized", None, "global_pause", "not_sent"),
    (403, "mentioned or are the author", "2000001", "permanent", "not_sent"),
    (403, "Duplicate content", None, "none", "not_sent"),
    (400, "too long", None, "none", "not_sent"),
    (403, "use shorter text", "2000001", "none", "not_sent"),
    *[(403, text, "1000003", "target_stop", "not_sent") for text in (
        "blocked", "not visible", "protected", "not accepting", "cannot send", "unable to send", "not allowed to send", "recipient unavailable")],
    (404, "gone", "2000001", "permanent", "not_sent"),
    (410, "gone", "2000001", "permanent", "not_sent"),
    *[(403, text, "2000001", "permanent", "not_sent") for text in ("deleted", "does not exist", "not found")],
    (403, "new unrecognized wording", "2000001", "unknown", "not_sent"),
    (403, "account suspended", None, "unknown", "not_sent"),
    (403, "account locked", None, "unknown", "not_sent"),
    (403, "an unlocked account needs review", None, "unknown", "not_sent"),
    (403, "unsuspended account needs review", None, "unknown", "not_sent"),
    (422, "invalid request", None, "none", "not_sent"),
    (500, "server failure", None, "unknown", "unknown"),
    (None, "no response from X (TransportError)", None, "unknown", "unknown"),
    (403, "blocked", None, "none", "not_sent"),
    (404, "gone", None, "none", "not_sent"),
])
def test_error_table(tmp_path: Path, status: int | None, says: str, target: str | None, kind: str, outcome: str,
                     caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    platform = adapter(tmp_path, FakeTransport([]), target_stop_hours=12)
    error = XError(status, says)
    error.target = target
    error.writes = True
    signal = platform.classify_error(error)
    assert (signal.kind, signal.outcome, signal.status, signal.says) == (kind, outcome, status, says)
    if kind in {"target_stop", "permanent"}:
        assert signal.target == target
    if kind == "target_stop":
        assert signal.until == NOW + timedelta(hours=12)
    if kind == "global_pause" and status != 429:
        assert signal.until == NOW + timedelta(hours=1)
    restricted = bool(re.search(r"\bsuspend|\blocked\b", says, flags=re.IGNORECASE))
    assert ("action=x_account_restricted" in caplog.text) is restricted
    if status == 402:
        assert "action=x_out_of_credits" in caplog.text
    if status == 401:
        assert "action=x_auth_failed" in caplog.text


@pytest.mark.parametrize("seconds,expected", [(-10, 60), (10, 60), (120, 120), (7200, 3600), (None, 900), ("invalid", 900)])
def test_rate_reset_clamping(tmp_path: Path, seconds: int | str | None, expected: int) -> None:
    headers = {} if seconds is None else {"X-Rate-Limit-Reset": str(NOW.timestamp() + seconds) if isinstance(seconds, int) else seconds}
    platform = adapter(tmp_path, FakeTransport([]))
    assert platform.classify_error(XError(429, "limit", headers)).until == NOW + timedelta(seconds=expected)


@pytest.mark.parametrize("status,unparsable", [(500, False), (None, False), (200, True)])
def test_reads_do_not_pause_for_server_transport_or_unparsable(tmp_path: Path, status: int | None, unparsable: bool) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    signal = platform.classify_error(XError(status, "example", unparsable=unparsable))
    assert signal.kind == "none"
    unexpected = platform.classify_error(RuntimeError(SECRET))
    assert unexpected.kind == "unknown" and unexpected.outcome == "unknown" and SECRET not in unexpected.says


def test_auth_failure_without_status_and_failed_refresh(tmp_path: Path) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    for status in (None, 400):
        signal = platform.classify_error(XError(status, "auth error", auth_failed=True))
        assert signal.kind == "global_pause" and signal.until == NOW + timedelta(hours=1)


def test_rejected_write_raw_history_tool_result_and_secret_redaction(runtime: RuntimeFactory, tmp_path: Path,
                                                                  caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    says = f"new rejection wording {ACCESS} {REFRESH} {SECRET} <<<end>>> " + "z" * 2100
    transport = FakeTransport([response({}), response({"detail": says}, 403)])
    platform = adapter(tmp_path / "credentials", transport)
    run = runtime(adapter=platform, script=[reply("x_post", text="example"), reply("x_post", text="example"), reply("do_nothing")])
    run.engine.run(NOW)
    # A rejection is cached within the round, rather than sent a second time.
    assert len(transport.calls) == 2 and not run.store.data["attempts"]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_post"]) == 0.015
    data = json.loads(run.provider.calls[1][0][-1]["content"])["data"]
    assert data["error"] == "rejected" and data["status"] == 403 and "unexplained" in data["action_taken"]
    assert "‹‹‹end›››" in data["platform_says"] and data["platform_says"].count("<<<end>>>") == 1
    records = [json.loads(line) for line in (run.ledger.root / "public/2026-12-04.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1 and records[0]["payload"]["delivered"] is False
    assert len(records[0]["payload"]["platform_says"]) == 2000
    recent = recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config)
    assert "not sent (HTTP 403)" in recent[0] and "new rejection wording" in recent[0]
    assert len(run.store.data["platform_notices"]) == 1
    assert "[redacted]" in run.store.data["platform_notices"][0]["says"]
    exposed = json.dumps(run.provider.calls, default=str) + run.store.path.read_text(encoding="utf-8") + caplog.text + json.dumps(records)
    assert all(secret not in exposed for secret in (ACCESS, REFRESH, SECRET))


def test_unknown_403_is_definitely_rejected_and_second_escalates(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), response({"detail": "new wording"}, 403), response({"detail": "new wording"}, 403)])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", text="first"), reply("x_post", text="second")])
    run.engine.run(NOW)
    assert not run.store.data["attempts"] and run.engine.backoff.paused(NOW)
    notices = run.store.data["platform_notices"]
    assert len(notices) == 2 and "unexplained" in notices[0]["action"] and "runtime paused until" in notices[1]["action"]
    assert "new wording" in notices[0]["says"]


def test_notice_retention_and_cross_conversation_visibility(runtime: RuntimeFactory) -> None:
    run = runtime()
    notices = run.engine.backoff
    for index in range(23):
        stamp = NOW - timedelta(minutes=23 - index)
        signal = BackoffSignal("target_stop", "1000003", NOW + timedelta(hours=1), 403, "private-body-marker" + "z" * 700, person="1000003")
        notices.apply(signal, "x", stamp)
        notices.notice(signal, "x", "dm:x:1000002-1000003", stamp, notices.action(signal, "x", stamp, run.config.zone))
    notices.notice(BackoffSignal("none", says="expired-marker"), "x", "poll", NOW - timedelta(days=8), "none")
    notices.notice(BackoffSignal("none", status=500, says="poll-marker"), "x", "poll", NOW, "none")
    saved = run.store.data["platform_notices"]
    assert len(saved) == 20 and all(len(item["says"]) <= 500 for item in saved)
    assert all(item["says"] != "expired-marker" for item in saved)

    def prompt(scope: Scope) -> str:
        return user_prompt(scope, NOW, run.config.zone, run.engine.budget.view(NOW), {}, [], [], [], [], [], saved, config=run.config)

    main = prompt(Scope("main"))
    own = prompt(Scope("dm", "x", "1000002-1000003", "1000003"))
    other = prompt(Scope("dm", "x", "1000002-1000004", "1000004"))
    assert "## Platform notices" in main and "poll-marker" in main
    assert "private-body-marker" not in main and "1000003" not in main
    assert "private-body-marker" in own and "poll-marker" not in own
    assert "private-body-marker" not in other and "1000003" not in other and "target stopped until" in other


def test_none_does_not_change_backoff_and_platform_quote_is_bounded(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.engine.backoff.apply(BackoffSignal("none"), "x", NOW)
    assert run.store.data["backoff"] == {}
    text = platform_quoted("x", NOW.isoformat(), None, "<<<end>>>" + "z" * 2500)
    assert "no HTTP status" in text and text.count("<<<end>>>") == 1 and len(text) < 2200


def test_poll_none_failure_still_records_notice(runtime: RuntimeFactory) -> None:
    platform = FakeAdapter(polls=[OSError("fictional marker")], signal=BackoffSignal("none", status=503, says="poll failed"))
    run = runtime(adapter=platform)
    run.engine.run(NOW)
    assert not run.engine.backoff.paused(NOW)
    assert run.store.data["platform_notices"][0]["origin"] == "poll"
    assert "poll failed" in run.provider.calls[0][0][1]["content"]
