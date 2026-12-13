from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, RuntimeFactory
from vessel.config import BackoffConfig, InstanceConfig
from vessel.core.backoff import Backoff
from vessel.core.budget import Budget
from vessel.core.state import StateStore
from vessel.types import BackoffSignal


def test_only_provider_and_drawing_share_monthly_budget(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("Asia/Shanghai"))
    model = budget.reserve("provider", 0.5, NOW)
    assert model is not None
    budget.settle(model, 0.4, NOW)
    drawing = budget.reserve("draw", 0.6, NOW)
    assert drawing is not None
    budget.settle(drawing, 0.6, NOW)
    assert budget.remaining(NOW) == 0
    assert budget.current(NOW)["spent"] == {"provider": "0.4", "draw": "0.6"}
    assert budget.reserve("provider", 0, NOW) is None
    budget.exhausted(NOW)
    assert caplog.text.count("action=budget_exhausted") == 1


def test_reservations_release_surplus_and_reject_shortfall(tmp_path: Path) -> None:
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("UTC"))
    token = budget.reserve("provider", 0.8, NOW)
    assert token is not None
    assert budget.reserve("draw", 0.3, NOW) is None
    budget.settle(token, 0.2, NOW)
    budget.settle(token, 0.2, NOW)
    assert budget.remaining(NOW) == Decimal("0.8")


def test_month_rollover_uses_instance_timezone(tmp_path: Path) -> None:
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("Asia/Shanghai"))
    before = datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc)
    token = budget.reserve("model", 1, before)
    assert token is not None
    budget.settle(token, 1, before)
    assert budget.exhausted(before)
    assert budget.remaining(before + timedelta(minutes=1)) == 1


def test_actual_overrun_and_old_reservations_do_not_reduce_new_month_budget(tmp_path: Path) -> None:
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("UTC"))
    token = budget.reserve("provider", 0.5, NOW)
    assert token is not None
    budget.settle(token, 1.2, NOW)
    assert budget.exhausted(NOW)
    later = datetime(2027, 1, 1, tzinfo=timezone.utc)
    held = budget.reserve("x", 0.3, later)
    assert held is not None
    following = datetime(2027, 2, 1, tzinfo=timezone.utc)
    assert budget.remaining(following) == 1
    assert held in budget.store.data["budget_history"]["2027-01"]["reservations"]
    budget.settle(held, 0.2, following)
    assert budget.store.data["budget_history"]["2027-01"]["spent"] == {}
    assert budget.store.data["platform_spend"]["2027-01"]["spent"] == {"x": "0.2"}
    assert budget.remaining(following) == 1


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_invalid_estimates(tmp_path: Path, value: float) -> None:
    with pytest.raises(ValueError):
        Budget(StateStore(tmp_path), 1, ZoneInfo("UTC")).reserve("model", value, NOW)


def test_global_target_and_permanent_stops(tmp_path: Path) -> None:
    backoff = Backoff(StateStore(tmp_path), BackoffConfig(), ["x"])
    until = NOW + timedelta(minutes=5)
    backoff.apply(BackoffSignal("target_stop", "post1", until), "x", NOW)
    assert backoff.stopped("x", "post1", NOW)
    assert not backoff.stopped("y", "post1", NOW)
    assert not backoff.stopped("x", "post1", until)
    backoff.apply(BackoffSignal("permanent", "post2"), "x", NOW)
    assert backoff.stopped("x", "post2", NOW + timedelta(days=400))
    backoff.apply(BackoffSignal("global_pause", until=until), "x", NOW)
    assert backoff.paused(NOW)
    assert not backoff.paused(until)


def test_unknown_error_window_and_configurable_pause(tmp_path: Path) -> None:
    backoff = Backoff(StateStore(tmp_path), BackoffConfig(unknown_window_minutes=10, unknown_pause_minutes=7), ["x"])
    backoff.apply(BackoffSignal("unknown"), "x", NOW)
    assert not backoff.paused(NOW)
    later = NOW + timedelta(minutes=11)
    backoff.apply(BackoffSignal("unknown"), "x", later)
    assert not backoff.paused(later)
    backoff.apply(BackoffSignal("unknown"), "x", later + timedelta(minutes=1))
    assert backoff.paused(later + timedelta(minutes=7))
    assert not backoff.paused(later + timedelta(minutes=8))


def test_paused_heartbeat_does_nothing(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.engine.backoff.apply(BackoffSignal("global_pause", until=NOW + timedelta(hours=1)), "x", NOW)
    run.engine.run(NOW)
    assert not run.adapter.polled
    assert not run.provider.calls


def test_exhausted_heartbeat_skips_opening_retry_and_poll_but_flushes(runtime: RuntimeFactory, config: InstanceConfig,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime(settings=replace(config, usd_per_month=0))
    run.memory.dirty.append("public/pending.md")
    run.memory.contents["public/pending.md"] = "pending"
    monkeypatch.setattr(run.memory, "retry_dirty", lambda: pytest.fail("No opening retry after budget exhaustion"))
    run.engine.run(NOW)
    assert run.backend.writes == [("public/pending.md", "pending")]
    assert not run.memory.dirty
    assert not run.adapter.polled
    assert not run.provider.calls

