from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeProvider
from tests.fakes.transport import FakeTransport, response
from tests.test_providers import PROTOCOLS, model, payload
from vessel.config import InstanceConfig
from vessel.core.budget import Budget, format_money, render_budget
from vessel.core.state import StateStore
from vessel.types import ChatResult, MemoryUnavailable, ProviderError, Scope, ToolCall


@pytest.mark.parametrize("actual,expected,action", [(0.1, "0.1", None), (None, "0.4", "provider_cost_estimated"),
                                                   (0.5, "0.5", "reservation_exceeded")])
def test_actual_unknown_or_exceeded_reservation(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture,
                                              actual: float | None, expected: str, action: str | None) -> None:
    caplog.set_level(logging.INFO)
    run = runtime(provider=FakeProvider([ChatResult(cost_usd=actual)], estimate=0.4))
    run.engine.run(NOW)
    assert run.engine.budget.current(NOW)["spent"]["model"] == expected
    assert run.engine.budget.remaining(NOW) == Decimal(5) - Decimal(expected)
    assert not run.engine.budget.current(NOW)["reservations"]
    if action:
        assert f"action={action}" in caplog.text


@pytest.mark.parametrize("kind,cost,pause", [("rate_limited", "0", 20), ("auth", "0", 60),
                                          ("rejected", "0", 0), ("unknown", "0.4", 0), ("exception", "0.4", 0)])
def test_provider_failure_settlement_and_pause(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture,
                                             kind: str, cost: str, pause: int) -> None:
    caplog.set_level(logging.INFO)
    error = RuntimeError("fictional-secret-marker") if kind == "exception" else ProviderError(kind, NOW + timedelta(minutes=20))
    run = runtime(provider=FakeProvider([error], estimate=0.4), events=(event(),))
    run.engine.run(NOW)
    assert len(run.provider.calls) == 1 and run.store.data["pending"]
    assert run.engine.budget.current(NOW)["spent"]["model"] == cost
    assert not run.engine.budget.current(NOW)["reservations"]
    assert run.engine.backoff.paused(NOW) == bool(pause)
    if pause:
        assert run.store.data["backoff"]["until"] == (NOW + timedelta(minutes=pause)).isoformat()
    assert f"action=provider_failed kind={'unknown' if kind == 'exception' else kind}" in caplog.text
    assert ("action=provider_auth_failed" in caplog.text) == (kind == "auth")
    assert "fictional-secret-marker" not in caplog.text


def test_real_provider_error_logs_omit_key_and_response(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                                     caplog: pytest.LogCaptureFixture) -> None:
    from tests.test_providers import FICTIONAL_KEY

    caplog.set_level(logging.INFO)
    provider = model(monkeypatch, "openai_chat", FakeTransport([response({"error": FICTIONAL_KEY}, 403)]))
    run = runtime(provider=provider)
    run.engine.run(NOW)
    assert "action=provider_failed kind=auth" in caplog.text and FICTIONAL_KEY not in caplog.text


def test_opaque_provider_state_is_preserved_in_followup(runtime: RuntimeFactory) -> None:
    state = {"protocol": "openai_responses", "data": [{"type": "reasoning", "encrypted_content": "example"}]}
    run = runtime(script=[ChatResult(tool_calls=(ToolCall("c", "memory_read", {"path": "public/a.md"}),), provider_state=state), ChatResult()])
    run.engine.run(NOW)
    assert run.provider.calls[1][0][2]["provider_state"] == state
    assert run.provider.calls[0][0][0]["role"] == "system" and run.provider.calls[0][0][1]["role"] == "user"


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_bad_protocol_arguments_reach_core_as_error(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    transport = FakeTransport([response(payload(protocol, "[bad"))])
    provider = model(monkeypatch, protocol, transport)
    # Use the actual decoder once, then end with a fake response after core validation.
    decoded = provider.chat([{"role": "system", "content": "example"}, {"role": "user", "content": "example"}], [], 16)
    run = runtime(script=[decoded, ChatResult()])
    run.engine.run(NOW)
    tool = json.loads(run.provider.calls[1][0][-1]["content"])
    assert tool["error"] and tool["data"] == "Tool arguments must be a JSON object"


@pytest.mark.parametrize("tool,args,backend_method", [("memory_read", {"path": "public/a.md"}, "read"),
    ("memory_search", {"query": "example"}, "search"), ("memory_list", {"prefix": "public/"}, "list")])
def test_memory_tools_report_unavailable(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                       tool: str, args: dict, backend_method: str) -> None:
    run = runtime(script=[ChatResult(tool_calls=(ToolCall("c", tool, args),)), ChatResult()])

    def unavailable(*args: object) -> None:
        raise MemoryUnavailable("fictional backend failure")

    monkeypatch.setattr(run.backend, backend_method, unavailable)
    run.engine.run(NOW)
    result = json.loads(run.provider.calls[1][0][-1]["content"])
    assert result["error"] and result["data"] == "Memory is temporarily unavailable; do not overwrite this file based on this read"


def test_entire_month_reservations_never_overspend_and_resume_next_month(runtime: RuntimeFactory, config: InstanceConfig,
                                                                     caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    provider = FakeProvider([ChatResult(cost_usd=0.31) for _ in range(100)], estimate=0.4)
    run = runtime(provider=provider, settings=replace(config, usd_per_month=5), adapter=FakeAdapter(poll_price=0))
    first = datetime(2026, 12, 1, tzinfo=timezone.utc)
    for day in range(31):
        run.engine.run(first + timedelta(days=day))
        assert run.engine.budget.view(first + timedelta(days=day))["spent"] <= 5
    assert len(provider.calls) == 15
    assert run.engine.budget.remaining(first + timedelta(days=30)) == Decimal("0.35")
    assert "reason=budget" in caplog.text
    run.engine.run(datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert len(provider.calls) == 16
    assert run.engine.budget.view(datetime(2027, 1, 1, tzinfo=timezone.utc))["spent"] == Decimal("0.31")


def test_budget_categories_counts_local_daily_and_reserved_balance(tmp_path: Path) -> None:
    budget = Budget(StateStore(tmp_path), 5, ZoneInfo("Asia/Shanghai"))
    now = datetime(2026, 12, 3, 18, tzinfo=timezone.utc)
    for category, amount in (("model", 0.2), ("model", 0.4), ("x_post", 0.5)):
        token = budget.reserve(category, amount, now)
        assert token
        budget.settle(token, amount, now)
    assert budget.reserve("model", 0.9, now)
    view = budget.view(now)
    assert view["today"] == Decimal("0.6") and view["remaining"] == Decimal("3.5")
    assert view["categories"] == {"model": {"amount": Decimal("0.6"), "count": 2}}
    assert budget.current(now)["daily"] == {"2026-12-04": "0.6"}
    assert "entries" not in budget.current(now)
    rendered = render_budget(view)
    assert "model $0.6000" in rendered and "x_post" not in rendered
    assert "2 calls, avg $0.3000" in rendered
    before = view["remaining"]
    budget.record_maintenance("example_check", 9, now)
    assert budget.view(now)["remaining"] == before
    assert "example_check" not in render_budget(budget.view(now))
    assert budget.store.data["maintenance"]["2026-12"][0]["usd"] == "9"


def test_many_settlements_keep_only_fixed_size_aggregates(tmp_path: Path) -> None:
    store = StateStore(tmp_path, dry_run=True)
    budget = Budget(store, 5, ZoneInfo("UTC"))
    token = budget.reserve("model", 0.001, NOW)
    assert token
    budget.settle(token, 0.001, NOW)
    small_size = len(json.dumps(store.data))
    for _ in range(2500):
        token = budget.reserve("model", 0.001, NOW)
        assert token
        budget.settle(token, 0.001, NOW)
    data = budget.current(NOW)
    assert set(data) == {"month", "spent", "reservations", "counts", "daily", "logged"}
    assert data["counts"] == {"model": 2501}
    assert data["daily"] == {"2026-12-04": "2.501"} and data["spent"] == {"model": "2.501"}
    assert not data["reservations"]
    # Only aggregate number widths may grow, not one record per settlement.
    assert len(json.dumps(store.data)) - small_size < 16
    store.dry_run = False
    store.save()
    assert StateStore(tmp_path).data == store.data


def test_legacy_entries_are_removed_from_current_and_all_archived_months(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.data["budget"] = {"month": "2026-12", "spent": {"model": "0.2"}, "reservations": {},
                            "counts": {"model": 1}, "daily": {"2026-12-04": "0.2"}, "entries": [{"usd": "0.2"}], "logged": False}
    for month in ("2026-10", "2026-11"):
        store.data["budget_history"][month] = {"month": month, "spent": {"provider": "0.2"},
            "reservations": {}, "entries": [{"usd": "0.2"}], "logged": False}
    store.data["budget_history"]["2026-11"]["reservations"]["old"] = {"pool": "model", "amount": "0.3"}
    store.save()
    restored = StateStore(tmp_path)
    budget = Budget(restored, 5, ZoneInfo("UTC"))
    migrated = StateStore(tmp_path).data
    assert "entries" not in migrated["budget"]
    assert all("entries" not in item for item in migrated["budget_history"].values())
    assert migrated["budget"]["spent"] == {"model": "0.2"}
    assert migrated["budget"]["counts"] == {"model": 1} and migrated["budget"]["daily"] == {"2026-12-04": "0.2"}
    assert migrated["budget_history"]["2026-11"]["reservations"]["old"]["amount"] == "0.3"
    budget.settle("old", 0.1, NOW)
    assert restored.data["budget_history"]["2026-11"]["spent"] == {"provider": "0.2", "model": "0.1"}
    budget.current(NOW + timedelta(days=31))
    assert "entries" not in restored.data["budget"]
    assert all("entries" not in item for item in StateStore(tmp_path).data["budget_history"].values())


def test_legacy_entries_cleanup_in_dry_run_does_not_rewrite_state(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    store.data["budget"] = {"month": "2026-12", "spent": {}, "reservations": {}, "entries": [], "logged": False}
    store.save()
    original = store.path.read_bytes()
    snapshot = StateStore(tmp_path, dry_run=True)
    budget = Budget(snapshot, 5, ZoneInfo("UTC"))
    assert "entries" not in budget.current(NOW)
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("date,days", [("2026-12-31", 1), ("2026-02-01", 28), ("2028-02-28", 2)])
def test_remaining_days_and_average(tmp_path: Path, date: str, days: int) -> None:
    budget = Budget(StateStore(tmp_path), 5, ZoneInfo("UTC"))
    view = budget.view(datetime.fromisoformat(date).replace(tzinfo=timezone.utc))
    assert view["days_left"] == days and view["per_day"] == Decimal(5) / days


def test_legacy_model_categories_are_merged_after_platform_migration(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    old = {"month": "2026-12", "spent": {"provider": "1.2", "x": "0.2", "model": "0.1"}, "reservations": {}, "logged": False}
    store.data["budget"] = old
    budget = Budget(store, 5, ZoneInfo("UTC"))
    view = budget.view(NOW)
    assert view["categories"]["model"]["amount"] == Decimal("1.3") and "x (other)" not in view["categories"]
    assert store.data["platform_spend"]["2026-12"]["spent"] == {"x": "0.2"}
    assert old["spent"] == {"provider": "1.2", "model": "0.1"}
    assert store.data["budget"] == old and "counts" not in old and "daily" not in old


@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002")])
def test_platform_tool_price_suffix_survives_dm_reconstruction(runtime: RuntimeFactory, scope: Scope) -> None:
    run = runtime(adapter=FakeAdapter(write_price=0.015))
    tools, _ = run.engine.sessions.tools(scope)
    spec = next(tool for tool in tools if tool.name == ("x_post" if scope.kind == "main" else "x_dm_reply"))
    assert spec.price_usd == 0.015 and spec.description.endswith(" About $0.0150 per call.")


@pytest.mark.parametrize("value,expected", [(1, "$1.00"), (0, "$0.0000"), (0.12345, "$0.1234")])
def test_amount_format(value: float, expected: str) -> None:
    assert format_money(value) == expected
