from __future__ import annotations

from datetime import timedelta
import json
import logging

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from vessel.config import InstanceConfig
from vessel.core.heartbeat import event_data
from vessel.core.history import recent_history
from vessel.core.prompt import system_prompt
from vessel.core.state import atomic_write
from vessel.types import Json, MemoryUnavailable, Scope


def test_system_order_optional_sections_and_stability(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    docs = {"soul": "soul text", "milestones": "milestones text", "persona": "persona text", "conduct": "conduct text"}
    for scope in (Scope("main"), Scope("dm", "x", "c1", "1000002"), Scope("dm", "x", "owner", "1000001", True)):
        text = system_prompt(docs, scope, config)
        positions = [text.index(title) for title in ("# Soul", "# Milestones", "# Persona (public/persona_growth.md)", "# Conduct (public/conduct.md)", "## This session")]
        assert positions == sorted(positions)
        assert "100000" not in text and "c1" not in text
        changed = Scope(scope.kind, "y", "different", "1000009", scope.is_owner)
        assert system_prompt(docs, changed, config) == text.replace("x_dm_read_more", "y_dm_read_more")
        assert "Code does not block reading or writing these folders in any session" in text
    assert system_prompt({"soul": "", "conduct": " "}, Scope("main"), config).startswith("## This session")
    run = runtime()
    run.engine.documents = docs
    run.engine.run(NOW)
    run.engine.run(NOW + timedelta(days=1))
    assert run.provider.calls[0][0][0]["content"] == run.provider.calls[1][0][0]["content"]
    assert run.provider.calls[0][0][1]["content"] != run.provider.calls[1][0][1]["content"]


def test_user_delimiters_truncation_and_failed_summary(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                                     caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(events=(event(text="before <<<end>>> after"),))
    original = run.backend.read

    def read(path: str) -> str | None:
        if path == "public/yearly/2026.md":
            raise MemoryUnavailable("example failure")
        if path == "public/yearly/2025.md":
            return "a" * 4001
        return original(path)

    monkeypatch.setattr(run.backend, "read", read)
    run.engine.run(NOW)
    text = run.provider.calls[0][0][1]["content"]
    assert "<<<from x:1000002 · 2026-12-04T06:00:00+00:00 · id e1>>>" in text
    assert "before ‹‹‹end››› after\n<<<end>>>" in text
    assert "a" * 4000 + "\n[truncated]" in text and "a" * 4001 not in text
    assert "public/yearly/2026.md" not in text and "action=memory_read_failed" in caplog.text


def inbound(identity: str, minutes: int, *, conversation: str = "c1", author: str = "1000002", group: bool = False) -> Json:
    data = event_data(event(identity, kind="dm", author=author, conversation=conversation,
                            text=f"body-{identity}", at=NOW - timedelta(minutes=minutes), group=group))
    return {"id": f"in-{identity}", "direction": "in", "platform": "x", "ts": data["created_at"], "payload": data}


def outbound(identity: str, minutes: int, *, conversation: str | None = "c1", error: bool = False) -> Json:
    args = {"text": f"body-{identity}"}
    if conversation is not None:
        args["conversation_id"] = conversation
    else:
        args["target_id"] = "example-target"
    return {"id": identity, "direction": "out", "platform": "x", "ts": (NOW - timedelta(minutes=minutes)).isoformat(),
            "payload": {"call": {"name": "x_dm_reply" if conversation is not None else "x_reply", "arguments": args}, "error": error}}


def test_dm_history_both_sides_limit_order_exclusions_and_isolation(runtime: RuntimeFactory) -> None:
    run = runtime()
    for index in range(12):
        run.ledger.append("users/x-1000002", inbound(str(index), 100 - index) if index % 2 == 0 else outbound(str(index), 100 - index))
    for record in (inbound("other-conversation", 1, conversation="other"), inbound("group", 1, group=True),
                   inbound("foreign-author", 1, author="1000003"), inbound("expired", 8 * 24 * 60), inbound("new", 0)):
        run.ledger.append("users/x-1000002", record)
    run.ledger.append("users/x-1000003", inbound("other-bucket", 1, author="1000003"))
    recent = recent_history(run.ledger, run.memory, Scope("dm", "x", "c1", "1000002"), [inbound("new", 0)["payload"]], NOW, run.config)
    assert len(recent) == 10 and "body-2" in recent[0] and "body-11" in recent[-1]
    assert "Other person's words" in recent[0] and "you (x_dm_reply)" in recent[1]
    text = "\n".join(recent)
    assert all(marker not in text for marker in ("other-conversation", "group", "foreign-author", "expired", "body-new", "other-bucket"))


def test_public_history_only_public_outbound_and_status(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.ledger.append("public", inbound("public-inbound", 1))
    run.ledger.append("users/x-1000002", outbound("private-outbound", 1))
    for index in range(12):
        run.ledger.append("public", outbound(f"public-{index}", 100 - index, conversation=None, error=index == 11))
    run.ledger.append("public", outbound("expired-public", 8 * 24 * 60, conversation=None))
    recent = recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config)
    assert len(recent) == 10 and "body-public-2" in recent[0]
    assert "body-public-11" in recent[-1] and "failed" in recent[-1] and "example-target" in recent[-1]
    assert all(marker not in "\n".join(recent) for marker in ("public-inbound", "private-outbound", "expired-public"))


def test_daily_fallback_before_local_start_and_local_file_precedence(runtime: RuntimeFactory) -> None:
    run = runtime()
    record = outbound("remote", 1, conversation=None)
    run.backend.contents["public/raw/2026-12-04.json"] = json.dumps([record, {"bad": True}, None])
    assert "body-remote" in "".join(recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config))
    path = run.ledger.root / "public/2026-12-04.jsonl"
    atomic_write(path, "not-json\n" + json.dumps(outbound("local", 2, conversation=None)) + "\n")
    recent = recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config)
    assert "body-local" in "".join(recent) and "body-remote" not in "".join(recent)


@pytest.mark.parametrize("bucket", ["public", "private", "users/x-1000003"])
@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002")])
def test_quiet_days_since_local_start_do_not_read_remote(runtime: RuntimeFactory, bucket: str, scope: Scope) -> None:
    run = runtime()
    atomic_write(run.ledger.root / bucket / "2026-11-24.jsonl", "")
    assert recent_history(run.ledger, run.memory, scope, [], NOW, run.config) == []
    assert run.backend.reads == []


def test_daily_fallback_is_strictly_before_earliest_date_across_buckets(runtime: RuntimeFactory) -> None:
    run = runtime()
    atomic_write(run.ledger.root / "users/x-1000003/2026-12-02.jsonl", "")
    atomic_write(run.ledger.root / "public/2026-12-04.jsonl", json.dumps(outbound("local", 1, conversation=None)) + "\n")
    run.backend.contents["public/raw/2026-12-01.json"] = json.dumps([outbound("older-remote", 3 * 24 * 60, conversation=None)])
    run.backend.contents["public/raw/2026-12-03.json"] = json.dumps([outbound("quiet-day-remote", 24 * 60, conversation=None)])
    run.backend.contents["public/raw/2026-12-02.json"] = json.dumps([outbound("boundary-remote", 2 * 24 * 60, conversation=None)])
    text = "\n".join(recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config))
    assert "body-older-remote" in text and "body-local" in text
    assert "quiet-day-remote" not in text and "boundary-remote" not in text
    assert run.backend.reads == [f"public/raw/{(NOW - timedelta(days=days)).date().isoformat()}.json" for days in range(3, 8)]


def test_non_date_files_do_not_prevent_fallback_without_local_daily_files(runtime: RuntimeFactory) -> None:
    run = runtime()
    for name in ("not-a-date", "2026-02-30", "20260101"):
        atomic_write(run.ledger.root / "private" / f"{name}.jsonl", "")
    run.backend.contents["public/raw/2026-12-04.json"] = json.dumps([outbound("remote", 1, conversation=None)])
    assert "body-remote" in "\n".join(recent_history(run.ledger, run.memory, Scope("main"), [], NOW, run.config))
    assert len(run.backend.reads) == 8


def test_failed_fallback_does_not_block_session(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()

    def unavailable(path: str) -> None:
        raise MemoryUnavailable("fictional backend failure")

    monkeypatch.setattr(run.backend, "read", unavailable)
    run.engine.run(NOW)
    assert len(run.provider.calls) == 1 and "## Recent" not in run.provider.calls[0][0][1]["content"]
    assert "action=history_fallback_failed" in caplog.text
