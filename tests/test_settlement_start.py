"""Settlement start dates and legacy reminders over offline state stores."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import tomllib
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import ROOT
from tests.fakes.openviking import OpenVikingTransport
from tests.test_instance_store import ROOT_URI, source
from vessel import __version__
from vessel.config import InstanceConfig
from vessel.core.reminders import due, pending_due
from vessel.core.state import StateStore, initial_state, write_json
from vessel.instance_store import StateMirror


ZONE = ZoneInfo("Asia/Shanghai")
BIRTH = datetime(2026, 12, 5, 6, tzinfo=timezone.utc)
NEW_YEAR = datetime(2027, 1, 1, 6, tzinfo=timezone.utc)
YEAR_END_REMINDERS = [
    {"kind": "day", "period": "2026-12-31"},
    {"kind": "week", "period": "2026-w52"},
    {"kind": "month", "period": "2026-12"},
    {"kind": "year", "period": "2026"},
]


def test_fresh_store_records_start_and_saves_without_reminders(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    assert store.data["settlement_start"] is None
    assert pending_due(store, BIRTH, ZONE, "04:30") == []
    assert store.data["settlement_start"] == "2026-12-05"
    saved = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved["settlement_start"] == "2026-12-05"
    assert saved["reminder_pending"] == []
    assert StateStore(tmp_path).data["settlement_start"] == "2026-12-05"


def test_birth_day_becomes_due_the_next_day(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    assert pending_due(store, BIRTH, ZONE, "04:30") == []
    expected = [{"kind": "day", "period": "2026-12-05"}]
    assert pending_due(store, BIRTH + timedelta(days=1), ZONE, "04:30") == expected
    restored = StateStore(tmp_path)
    assert restored.data["reminder_pending"] == expected
    assert restored.data["settlement_start"] == "2026-12-05"


@pytest.mark.parametrize("now,kind,period", [
    (datetime(2026, 12, 7, 6, tzinfo=timezone.utc), "week", "2026-w49"),
    (NEW_YEAR, "month", "2026-12"),
    (NEW_YEAR, "year", "2026"),
])
def test_periods_containing_birth_become_due(tmp_path: Path, now: datetime, kind: str, period: str) -> None:
    store = StateStore(tmp_path)
    assert pending_due(store, BIRTH, ZONE, "04:30") == []
    restored = StateStore(tmp_path)
    reminders = pending_due(restored, now, ZONE, "04:30")
    assert {"kind": kind, "period": period} in reminders
    assert restored.data["settlement_start"] == "2026-12-05"
    assert StateStore(tmp_path).data["reminder_pending"] == reminders


@pytest.mark.parametrize("done,expected", [
    ({}, YEAR_END_REMINDERS),
    ({"day": ["2026-12-31"], "month": ["2026-12"]},
     [YEAR_END_REMINDERS[1], YEAR_END_REMINDERS[3]]),
])
def test_due_without_start_preserves_original_periods(done: dict[str, list[str]],
                                                    expected: list[dict[str, str]]) -> None:
    assert due(NEW_YEAR, ZONE, "04:30", done) == expected
    assert due(NEW_YEAR, ZONE, "04:30", done, start=None) == expected


@pytest.mark.parametrize("start,expected", [
    (date(2026, 12, 26), YEAR_END_REMINDERS),
    (date(2026, 12, 27), YEAR_END_REMINDERS),
    (date(2026, 12, 28), [YEAR_END_REMINDERS[0], *YEAR_END_REMINDERS[2:]]),
    (date(2026, 12, 31), [YEAR_END_REMINDERS[0], *YEAR_END_REMINDERS[2:]]),
    (date(2027, 1, 1), []),
])
def test_due_filters_only_periods_ending_before_start(start: date, expected: list[dict[str, str]]) -> None:
    assert due(NEW_YEAR, ZONE, "04:30", {}, start=start) == expected


def test_due_with_start_still_honors_completed_periods_and_settlement_time() -> None:
    start = date(2026, 12, 31)
    before = datetime(2026, 12, 31, 20, 29, tzinfo=timezone.utc)
    done = {"day": ["2026-12-31"], "month": ["2026-12"]}
    assert due(before, ZONE, "04:30", done, start=start) == []
    assert due(before + timedelta(minutes=1), ZONE, "04:30", done, start=start) == [YEAR_END_REMINDERS[3]]


@pytest.mark.parametrize("zone,expected", [("Asia/Shanghai", "2026-12-05"), ("UTC", "2026-12-04")])
def test_start_uses_instance_date_even_before_settlement_time(tmp_path: Path, zone: str, expected: str) -> None:
    store = StateStore(tmp_path)
    now = datetime(2026, 12, 4, 20, tzinfo=timezone.utc)
    assert pending_due(store, now, ZoneInfo(zone), "04:30") == []
    assert store.data["settlement_start"] == expected
    assert StateStore(tmp_path).data["settlement_start"] == expected


@pytest.mark.parametrize("missing_start", [False, True])
def test_legacy_pending_survives_new_start(tmp_path: Path, missing_start: bool) -> None:
    old = [
        {"kind": "day", "period": "2026-12-04"},
        {"kind": "week", "period": "2026-w48"},
        {"kind": "month", "period": "2026-11"},
        {"kind": "year", "period": "2025"},
    ]
    state = initial_state()
    state["reminder_pending"] = old
    if missing_start:
        del state["settlement_start"]
    write_json(tmp_path / "state.json", state)
    store = StateStore(tmp_path)
    assert store.data["settlement_start"] is None
    assert pending_due(store, BIRTH, ZONE, "04:30") == old
    restored = StateStore(tmp_path)
    assert restored.data["settlement_start"] == "2026-12-05"
    assert restored.data["reminder_pending"] == old
    assert pending_due(restored, BIRTH + timedelta(days=1), ZONE, "04:30") == [
        *old, {"kind": "day", "period": "2026-12-05"},
    ]


def test_legacy_mirror_defaults_start_without_migration(tmp_path: Path, config: InstanceConfig) -> None:
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": json.dumps({"version": 1})})
    store = StateStore(tmp_path)
    StateMirror(source(transport), store, config).start(BIRTH)
    assert store.data["settlement_start"] is None
    assert pending_due(store, BIRTH, ZONE, "04:30") == []
    assert StateStore(tmp_path).data["settlement_start"] == "2026-12-05"


def test_start_is_not_replaced_by_later_calls_or_restart(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.data["settlement_start"] = "2026-01-15"
    pending_due(store, BIRTH, ZONE, "04:30")
    pending_due(store, NEW_YEAR, ZONE, "04:30")
    assert store.data["settlement_start"] == "2026-01-15"
    restored = StateStore(tmp_path)
    pending_due(restored, NEW_YEAR + timedelta(days=1), ZONE, "04:30")
    assert StateStore(tmp_path).data["settlement_start"] == "2026-01-15"


@pytest.mark.parametrize("existing", [False, True])
def test_dry_run_records_start_in_memory_without_writing(tmp_path: Path, existing: bool) -> None:
    directory = tmp_path / "runtime"
    original = StateStore(directory)
    if existing:
        original.save()
    before = original.path.read_bytes() if existing else None
    store = StateStore(directory, dry_run=True)
    assert pending_due(store, BIRTH, ZONE, "04:30") == []
    assert store.data["settlement_start"] == "2026-12-05"
    assert pending_due(store, BIRTH + timedelta(days=1), ZONE, "04:30") == [
        {"kind": "day", "period": "2026-12-05"},
    ]
    assert store.data["settlement_start"] == "2026-12-05"
    assert store.data["reminder_pending"] == []
    if existing:
        assert store.path.read_bytes() == before
        assert StateStore(directory).data["settlement_start"] is None
    else:
        assert not directory.exists()


def test_version_and_bot_update_entry() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == __version__ == "0.12.1"
    updates = (ROOT / "UPDATES.md").read_text(encoding="utf-8")
    assert "## 0.8.0\n" in updates
    assert "Settlement reminders no longer ask you to summarize periods that ended before you first started." in updates
