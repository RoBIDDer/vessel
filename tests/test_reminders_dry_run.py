from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeMemory
from vessel.__main__ import main
from vessel.core.reminders import due, pending_due, settle_done
from vessel.core.state import StateStore
from vessel.types import ChatResult, PollResult, ToolCall


def test_before_and_after_settlement_time() -> None:
    zone = ZoneInfo("Asia/Shanghai")
    before = datetime(2026, 12, 3, 20, 29, tzinfo=timezone.utc)
    assert due(before, zone, "04:30", {}) == []
    reminders = due(before + timedelta(minutes=1), zone, "04:30", {})
    assert {"kind": "day", "period": "2026-12-03"} in reminders


def test_monday_month_and_year_boundaries() -> None:
    zone = ZoneInfo("UTC")
    monday = datetime(2026, 12, 7, 5, tzinfo=timezone.utc)
    assert {"kind": "week", "period": "2026-w49"} in due(monday, zone, "04:30", {})
    new_year = datetime(2027, 1, 1, 5, tzinfo=timezone.utc)
    reminders = due(new_year, zone, "04:30", {})
    assert {"kind": "month", "period": "2026-12"} in reminders
    assert {"kind": "year", "period": "2026"} in reminders
    assert {"kind": "day", "period": "2026-12-31"} in reminders


def test_settle_done_suppresses_and_unacknowledged_reminders_survive_next_day(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.data["settlement_start"] = "2025-01-01"
    reminders = pending_due(store, NOW, ZoneInfo("UTC"), "04:30")
    settle_done(store, "day", "2026-12-03", reminders)
    assert {"kind": "day", "period": "2026-12-03"} not in pending_due(store, NOW, ZoneInfo("UTC"), "04:30")
    previous_week = next(item for item in reminders if item["kind"] == "week")
    assert previous_week in pending_due(StateStore(tmp_path), NOW + timedelta(days=8), ZoneInfo("UTC"), "04:30")
    with pytest.raises(ValueError):
        settle_done(store, "month", "2099-12", reminders)


def snapshot(path: Path) -> dict[str, bytes]:
    return {file.relative_to(path).as_posix(): file.read_bytes() for file in path.rglob("*") if file.is_file()}


@pytest.mark.parametrize("existing", [False, True])
def test_dry_run_writes_nothing_and_still_polls_and_chats(runtime: RuntimeFactory, tmp_path: Path, existing: bool,
                                                        caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    directory = tmp_path / "dry"
    if existing:
        original = runtime(data_dir=directory)
        original.engine.run(NOW)
        original.memory.backend = FakeMemory(failures=1)
        original.memory.write("public/pending.md", "pending marker")
    before = snapshot(tmp_path)
    adapter = FakeAdapter(polls=[PollResult((event(),))])
    backend = FakeMemory()
    run = runtime(data_dir=directory, dry_run=True, adapter=adapter, backend=backend, script=[
        ChatResult(tool_calls=(ToolCall("a", "x_post", {"text": "example"}),)),
        ChatResult(tool_calls=(ToolCall("b", "memory_write", {"path": "public/example.md", "text": "example"}),)),
        ChatResult(tool_calls=(ToolCall("c", "settle_done", {"kind": "day", "period": "2026-12-03"}),)),
        ChatResult(),
    ])
    run.store.data["settlement_start"] = "2025-01-01"
    run.engine.run(NOW)
    assert snapshot(tmp_path) == before
    assert adapter.polled and run.provider.calls
    assert not adapter.executed
    assert not backend.writes
    assert "action=dry_run_skip" in caplog.text


def test_cli_dry_run_uses_example_without_creating_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Read only the fictional example and use a temporary data path.
    import vessel.__main__ as entry
    from dataclasses import replace
    from vessel.config import load_config

    settings = replace(load_config(ROOT / "instances/example"), data_dir=str(tmp_path / "absent"))
    monkeypatch.setattr(entry, "load_config", lambda path: settings)
    assert main(["run", "--instance", str(ROOT / "instances/example"), "--once", "--dry-run"]) == 0
    assert not list(tmp_path.iterdir())


def test_dry_run_logs_each_resource_once_and_resets_next_heartbeat(runtime: RuntimeFactory,
                                                                  tmp_path: Path,
                                                                  caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    script = [
        ChatResult(tool_calls=(ToolCall("a", "x_post", {"text": "first"}),
                               ToolCall("b", "x_post", {"text": "second"}))),
        ChatResult(tool_calls=(ToolCall("c", "memory_write", {"path": "public/a.md", "text": "first"}),
                               ToolCall("d", "memory_write", {"path": "public/b.md", "text": "second"}))),
        ChatResult(tool_calls=(ToolCall("e", "settle_done", {"kind": "day", "period": "2026-12-03"}),
                               ToolCall("f", "settle_done", {"kind": "day", "period": "2026-12-03"}))),
        ChatResult(),
    ]
    adapter = FakeAdapter(polls=[PollResult((event("first"), event("second"))),
                                PollResult((event("third"), event("fourth")))])
    run = runtime(dry_run=True, adapter=adapter, script=script * 2)
    run.store.data["settlement_start"] = "2025-01-01"
    run.memory.contents["public/pending.md"] = "pending"
    run.memory.dirty.append("public/pending.md")
    before = snapshot(tmp_path)
    for now in (NOW, NOW + timedelta(minutes=10)):
        caplog.clear()
        run.engine.run(now)
        lines = [record.getMessage() for record in caplog.records
                 if record.getMessage().startswith("action=dry_run_skip ")]
        assert set(lines) == {f"action=dry_run_skip resource={resource}" for resource in
                              ("state", "ledger", "memory", "platform_action", "settlement", "dirty_retry")}
        assert len(lines) == 6
        assert snapshot(tmp_path) == before
    assert len(run.adapter.polled) == 2
    assert len(run.provider.calls) == 8
    assert not run.backend.writes and not run.adapter.executed

