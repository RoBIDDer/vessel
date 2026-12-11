from __future__ import annotations

from pathlib import Path
import tomllib

import pytest

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from vessel import __version__
from vessel.config import InstanceConfig
from vessel.core.prompt import MONTH_REVIEW_NOTE, user_prompt
from vessel.core.reminders import pending_due, settle_done
from vessel.core.state import StateStore
from vessel.types import Scope


OTHER_REMINDERS = [
    {"kind": "day", "period": "2026-12-03"},
    {"kind": "week", "period": "2026-w48"},
    {"kind": "year", "period": "2025"},
]
DM_SCOPES = [Scope("dm", "x", "c1", "1000002"), Scope("dm", "x", "owner", "1000001", True)]


def user_text(runtime: RuntimeFactory, scope: Scope, reminders: list[dict[str, str]]) -> str:
    run = runtime()
    return user_prompt(scope, NOW, run.config.zone, run.engine.budget.view(NOW), {}, [], [], [], [], reminders,
                       config=run.config)


@pytest.mark.parametrize("period", ["2026-11", "2026-10"])
def test_main_month_reminder_includes_review_note(runtime: RuntimeFactory, period: str) -> None:
    text = user_text(runtime, Scope("main"), [{"kind": "month", "period": period}])
    line = text.split("## Reminders\n", 1)[1]
    assert line.startswith(f"month: {period}")
    assert line == f"month: {period} — {MONTH_REVIEW_NOTE}"
    for path in ("public/milestones.md", "private/milestones.md", "public/persona_growth.md"):
        assert path in line


def test_day_week_year_lines_remain_unchanged_alongside_month(runtime: RuntimeFactory) -> None:
    reminders = [OTHER_REMINDERS[0], {"kind": "month", "period": "2026-11"}, *OTHER_REMINDERS[1:]]
    text = user_text(runtime, Scope("main"), reminders)
    lines = text.split("## Reminders\n", 1)[1].splitlines()
    assert lines == ["day: 2026-12-03", f"month: 2026-11 — {MONTH_REVIEW_NOTE}",
                     "week: 2026-w48", "year: 2025"]
    assert text.count(MONTH_REVIEW_NOTE) == 1


@pytest.mark.parametrize("reminders", [[], OTHER_REMINDERS])
def test_without_month_user_prompt_has_no_review_note(runtime: RuntimeFactory,
                                                     reminders: list[dict[str, str]]) -> None:
    text = user_text(runtime, Scope("main"), reminders)
    assert MONTH_REVIEW_NOTE not in text


@pytest.mark.parametrize("scope", DM_SCOPES)
def test_dm_omits_reminders_and_review_note(runtime: RuntimeFactory, scope: Scope) -> None:
    text = user_text(runtime, scope, [*OTHER_REMINDERS, {"kind": "month", "period": "2026-11"}])
    assert "## Reminders" not in text
    assert MONTH_REVIEW_NOTE not in text


@pytest.mark.parametrize("scope", [Scope("main"), *DM_SCOPES])
def test_system_prompt_stays_identical_with_and_without_month(runtime: RuntimeFactory, tmp_path: Path,
                                                            scope: Scope) -> None:
    incoming = () if scope.kind == "main" else (event(kind="dm", author=scope.user_id,
                                                     conversation=scope.conversation_id),)
    systems: list[str] = []
    users: list[str] = []
    for has_month in (False, True):
        run = runtime(events=incoming, data_dir=tmp_path / f"month-{has_month}")
        run.store.data["settlement_start"] = "2025-01-01"
        if not has_month:
            run.store.data["settlements"]["month"] = ["2026-11"]
        run.engine.run(NOW)
        messages = run.provider.calls[0 if scope.kind == "main" else 1][0]
        systems.append(messages[0]["content"])
        users.append(messages[1]["content"])
    assert systems[0] == systems[1]
    assert all(MONTH_REVIEW_NOTE not in text for text in systems)
    assert MONTH_REVIEW_NOTE not in users[0]
    assert (MONTH_REVIEW_NOTE in users[1]) == (scope.kind == "main")


def test_month_settle_done_accepts_original_key_after_rendering(runtime: RuntimeFactory, tmp_path: Path,
                                                              config: InstanceConfig) -> None:
    store = StateStore(tmp_path / "settlement")
    store.data["settlement_start"] = "2025-01-01"
    reminders = pending_due(store, NOW, config.zone, "04:30")
    original = [dict(item) for item in reminders]
    period = "2026-11"
    assert {"kind": "month", "period": period} in reminders
    assert MONTH_REVIEW_NOTE in user_text(runtime, Scope("main"), reminders)
    assert reminders == original
    settle_done(store, "month", period, reminders)
    restored = StateStore(tmp_path / "settlement")
    assert restored.data["settlements"]["month"] == [period]
    assert {"kind": "month", "period": period} not in pending_due(restored, NOW, config.zone, "04:30")


def test_version_and_bot_update_entry() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == __version__ == "0.12.1"
    assert "## 0.8.0\n" in (ROOT / "UPDATES.md").read_text(encoding="utf-8")
