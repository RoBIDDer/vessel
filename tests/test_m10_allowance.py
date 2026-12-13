"""Allowance isolation, legacy migration and offline platform integration."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeAdapter
from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.images import KEY, settings as image_settings
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from tests.test_m10_private import open_call, page, seed
from tests.test_sessions import reply
from tests.test_x_chat import SCOPE, message, platform, public
from vessel import __version__
from vessel.config import InstanceConfig
from vessel.core.budget import ALLOWANCE_POOLS, Budget, is_allowance_pool, render_budget
from vessel.core.lifecycle import Lifecycle
from vessel.core.prompt import system_prompt, user_prompt
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.types import ChatResult, Json, ReconcileResult, Scope, ToolCall, ToolResult


PLATFORM_POOLS = ("x_poll", "x_post", "x_read_timeline", "x_dm_open", "x_dm_reply",
                  "x_dm_read_more", "image_view", "x_reconcile", "future_platform")
ALLOWANCE_NOTE = ("The allowance covers only model calls (conversation and thinking) and drawing; "
                  "actions on platforms cost you nothing.")
SYSTEM_NOTE = ("The budget covers only model calls (conversation and thinking) and drawing; "
               "actions on platforms cost you nothing. When it runs out the whole heartbeat stops; "
               "it resumes on the first day of next month.")


@pytest.mark.parametrize("pool", PLATFORM_POOLS)
@pytest.mark.parametrize("actual", [None, 0.0, 0.03])
def test_platform_settlement_never_changes_allowance(tmp_path: Path, pool: str, actual: float | None) -> None:
    store = StateStore(tmp_path)
    budget = Budget(store, 0.001, ZoneInfo("Asia/Shanghai"))
    before = budget.view(NOW)
    token = budget.reserve(pool, 0.2, NOW)
    assert token is not None
    assert budget.current(NOW)["reservations"][token] == {
        "pool": pool, "amount": "0.2", "ts": NOW.isoformat(), "platform": True}
    assert budget.remaining(NOW) == before["remaining"]
    budget.settle(token, actual, NOW)
    budget.settle(token, actual, NOW)
    expected = "0.2" if actual is None else str(actual)
    assert store.data["platform_spend"] == {"2026-12": {"spent": {pool: expected}, "counts": {pool: 1}}}
    assert budget.current(NOW)["spent"] == budget.current(NOW)["counts"] == budget.current(NOW)["daily"] == {}
    assert not budget.current(NOW)["reservations"]
    assert budget.view(NOW) == before
    assert StateStore(tmp_path).data == store.data


@pytest.mark.parametrize("estimate", [0.2, math.inf])
@pytest.mark.parametrize("actual", [None, 0.03])
def test_platform_reservation_is_allowed_when_allowance_is_exhausted(
        tmp_path: Path, estimate: float, actual: float | None) -> None:
    budget = Budget(StateStore(tmp_path), 0, ZoneInfo("UTC"))
    token = budget.reserve("x_poll", estimate, NOW)
    assert token is not None and budget.exhausted(NOW)
    amount = "0" if math.isinf(estimate) else "0.2"
    assert budget.current(NOW)["reservations"][token]["amount"] == amount
    budget.settle(token, actual, NOW)
    spent = budget.store.data["platform_spend"]["2026-12"]
    assert Decimal(spent["spent"]["x_poll"]) == Decimal(amount if actual is None else str(actual))
    assert spent["counts"] == {"x_poll": 1} and budget.remaining(NOW) == 0


@pytest.mark.parametrize("pool", ["model", "model_deep", "provider", "draw"])
def test_only_allowance_pools_reserve_and_charge_the_ceiling(tmp_path: Path, pool: str) -> None:
    assert ALLOWANCE_POOLS == {"model", "model_deep", "provider", "draw"} and is_allowance_pool(pool)
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("UTC"))
    token = budget.reserve(pool, 0.4, NOW)
    assert token is not None and "platform" not in budget.current(NOW)["reservations"][token]
    assert budget.remaining(NOW) == Decimal("0.6")
    assert budget.reserve(pool, 0.7, NOW) is None
    budget.settle(token, 0.3, NOW)
    assert budget.remaining(NOW) == Decimal("0.7")
    assert budget.current(NOW)["spent"] == {pool: "0.3"}
    assert budget.current(NOW)["counts"] == {pool: 1}
    assert budget.current(NOW)["daily"] == {"2026-12-04": "0.3"}
    assert not budget.store.data.get("platform_spend")


@pytest.mark.parametrize("pool", ["model", "x_poll"])
def test_late_settlement_uses_reservation_month_in_instance_timezone(tmp_path: Path, pool: str) -> None:
    budget = Budget(StateStore(tmp_path), 1, ZoneInfo("Asia/Shanghai"))
    before = datetime(2026, 12, 31, 15, 59, tzinfo=timezone.utc)
    token = budget.reserve(pool, 0.3, before)
    assert token is not None
    after = before + timedelta(minutes=2)
    budget.settle(token, 0.2, after)
    previous = budget.store.data["budget_history"]["2026-12"]
    assert budget.remaining(after) == 1 and not previous["reservations"]
    if pool == "model":
        assert previous["daily"] == {"2026-12-31": "0.2"} and previous["spent"] == {pool: "0.2"}
    else:
        assert budget.store.data["platform_spend"] == {"2026-12": {"spent": {pool: "0.2"}, "counts": {pool: 1}}}
        assert previous["spent"] == previous["counts"] == previous["daily"] == {}


@pytest.mark.parametrize("dry_run", [False, True])
def test_migration_accumulates_all_months_marks_reservations_and_is_idempotent(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool) -> None:
    store = StateStore(tmp_path)
    for month in ("2026-12", "2026-11"):
        data = {"month": month, "spent": {pool: "0.1" for pool in
                ("model", "provider", "draw", "x_poll", "x_post", "image_view")},
                "counts": {pool: 2 for pool in ("model", "provider", "draw", "x_poll", "x_post", "image_view")},
                "reservations": {"platform-" + month: {"pool": "x_post", "amount": "3", "ts": NOW.isoformat()},
                                 "model-" + month: {"pool": "model", "amount": "0.2", "ts": NOW.isoformat()}},
                "daily": {month + "-04": "0.6"}, "logged": True}
        # Spent and count keys may differ in old state.
        data["counts"]["count_only"] = 4
        if month == "2026-12":
            store.data["budget"] = data
        else:
            store.data["budget_history"][month] = data
    store.data["platform_spend"] = {"2026-12": {"spent": {"x_post": "0.4"}, "counts": {"x_post": 3}}}
    store.save()
    original = store.path.read_bytes()
    migrated = StateStore(tmp_path, dry_run=dry_run)
    saves: list[bool] = []
    save = migrated.save

    def counted_save() -> None:
        saves.append(True)
        save()

    monkeypatch.setattr(migrated, "save", counted_save)
    budget = Budget(migrated, 5, ZoneInfo("UTC"))
    assert len(saves) == 1
    for month, data in (("2026-12", migrated.data["budget"]), ("2026-11", migrated.data["budget_history"]["2026-11"])):
        assert data["spent"] == {"model": "0.1", "provider": "0.1", "draw": "0.1"}
        assert data["counts"] == {"model": 2, "provider": 2, "draw": 2}
        assert data["daily"] == {month + "-04": "0.6"}
        assert data["reservations"]["platform-" + month]["platform"] is True
        assert "platform" not in data["reservations"]["model-" + month]
        expected_post, count = ("0.5", 5) if month == "2026-12" else ("0.1", 2)
        assert migrated.data["platform_spend"][month] == {
            "spent": {"x_poll": "0.1", "x_post": expected_post, "image_view": "0.1"},
            "counts": {"x_poll": 2, "x_post": count, "image_view": 2, "count_only": 4}}
    assert budget.remaining(NOW) == Decimal("4.5")
    snapshot = deepcopy(migrated.data)
    Budget(migrated, 5, ZoneInfo("UTC"))
    assert migrated.data == snapshot and len(saves) == 1
    if dry_run:
        assert store.path.read_bytes() == original
    else:
        assert StateStore(tmp_path).data == snapshot
    budget.settle("platform-2026-12", None, NOW)
    assert migrated.data["platform_spend"]["2026-12"]["spent"]["x_post"] == "3.5"
    assert budget.remaining(NOW) == Decimal("4.5")


def test_low_allowance_still_reads_every_mention_page(runtime: RuntimeFactory, tmp_path: Path,
                                                    config: InstanceConfig) -> None:
    transport = FakeTransport([response({"data": [post(str(2000010 - index))],
        "meta": {"next_token": f"page-{index + 1}"} if index < 4 else {}}) for index in range(5)])
    x = adapter(tmp_path / "credentials", transport)
    run = runtime(adapter=x, settings=replace(config, usd_per_month=0.001))
    limits = run.engine.run(NOW)
    assert len(transport.calls) == 5 and not transport.responses
    assert limits.new_events == 5 and limits.main_completed and not limits.budget_blocked
    assert run.engine.budget.remaining(NOW) == Decimal("0.001")
    assert run.store.data["poll_progress"]["x"] == {}
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"]) == pytest.approx(0.025)


def test_legacy_outbound_reservation_recovers_into_platform_accounting_once(runtime: RuntimeFactory) -> None:
    x = FakeAdapter(write_price=0.2, results=[OSError("simulated unknown write")])
    run = runtime(adapter=x, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    attempt = next(iter(run.store.data["attempts"].values()))
    reservation = run.engine.budget.current(NOW)["reservations"][attempt["reservation"]]
    del reservation["platform"]
    # Reconstruct a pre-upgrade state with a write still awaiting reconciliation.
    old_platform = run.store.data.pop("platform_spend")["2026-12"]
    for field in ("spent", "counts"):
        run.store.data["budget"][field].update(old_platform[field])
    run.store.save()
    recovered = FakeAdapter(write_price=0.2, reconciliations=[ReconcileResult("sent", "2000009", 0.03)])
    restored = runtime(adapter=recovered, data_dir=run.data_dir)
    assert restored.engine.budget.remaining(NOW) == 5
    held = restored.engine.budget.current(NOW)["reservations"][attempt["reservation"]]
    assert held["platform"] is True
    restored.engine.sessions.recover(NOW + timedelta(minutes=2))
    snapshot = deepcopy(restored.store.data)
    restored.engine.sessions.recover(NOW + timedelta(minutes=3))
    assert restored.store.data == snapshot and len(recovered.reconciled) == 1
    assert not restored.store.data["attempts"] and not restored.engine.budget.current(NOW)["reservations"]
    platform_month = restored.store.data["platform_spend"]["2026-12"]
    assert platform_month["counts"] == {"x_poll": 1, "x_reconcile": 1, "x_post": 1}
    assert platform_month["spent"]["x_post"] == "0.2" and platform_month["spent"]["x_reconcile"] == "0.03"
    assert restored.engine.budget.remaining(NOW) == 5


def test_low_allowance_dm_open_and_read_more_read_requested_counts(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: InstanceConfig) -> None:
    fake = FakeChatCrypto({f"encoded-{identity}": message(identity) for identity in
                           ("3000009", "3000008", "3000007", "3000006")})
    x, transport, _ = platform(tmp_path / "credentials", monkeypatch, [public(), page("3000009", "p8"),
        page("3000008", "p7"), page("3000007", "p6"), page("3000006", "p5"), response({})], fake)
    seed(x)
    run = runtime(adapter=x, settings=replace(config, usd_per_month=0.001), script=[
        ChatResult(tool_calls=(open_call(2),)), ChatResult()])
    run.store.data["adapter_data"]["x"] = x.data
    # Keep each tool in its own scope, while exercising the real core execute path.
    limits = Limits()
    result = run.engine.sessions.run(Scope("main"), "system", "user", [], NOW, limits, [])
    assert result.completed
    opened = next(item for item in run.engine.sessions.recorded if item.get("name") == "x_dm_open")
    assert json.loads(opened["content"])["data"]["read"] == 2
    assert "cost_usd" not in opened["content"] and "private &" not in opened["content"]
    # Continue the requested older messages in the private scope.
    run.provider.script.extend([reply("x_dm_read_more", count=2), ChatResult()])
    private = run.engine.sessions.run(SCOPE, "system", "user", [], NOW, limits, [])
    assert private.completed and len(transport.calls) == 6 and not transport.responses
    spent = run.store.data["platform_spend"]["2026-12"]
    assert spent["counts"] == {"x_dm_open": 1, "x_dm_read_more": 1}
    assert all(float(amount) == 0.02 for amount in spent["spent"].values())
    assert run.engine.budget.remaining(NOW) == Decimal("0.001") and not limits.budget_blocked
    more = next(item for item in run.engine.sessions.recorded if item.get("name") == "x_dm_read_more")
    assert json.loads(more["content"])["data"]["read"] == 2 and "cost_usd" not in more["content"]


@pytest.mark.parametrize("pool,args", [("x_post", {"text": "example"}), ("x_read_timeline", {"count": 5})])
def test_finite_platform_tools_receive_unlimited_max_cost_with_low_allowance(
        runtime: RuntimeFactory, tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        pool: str, args: Json) -> None:
    result = response({"data": {"id": "2000009"}}) if pool == "x_post" else response({"data": [post()]})
    transport = FakeTransport([response({}), result])
    x = adapter(tmp_path / "credentials", transport)
    execute = x.execute
    caps: list[float] = []

    def checked(call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        caps.append(max_cost)
        return execute(call, scope, max_cost=max_cost)

    monkeypatch.setattr(x, "execute", checked)
    run = runtime(adapter=x, settings=replace(config, usd_per_month=0.001), script=[reply(pool, **args), ChatResult()])
    limits = run.engine.run(NOW)
    assert caps == [math.inf] and len(transport.calls) == 2 and not transport.responses
    assert pool in run.store.data["platform_spend"]["2026-12"]["spent"]
    assert not limits.budget_blocked and run.engine.budget.remaining(NOW) == Decimal("0.001")


@pytest.mark.parametrize("scope", [Scope("main"), SCOPE])
def test_prompts_and_real_x_tools_hide_platform_prices(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        config: InstanceConfig, scope: Scope) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    x, _, _ = platform(tmp_path / "credentials", monkeypatch, [])
    selected = replace(config, images={"models": {"imagine": image_settings()}, "references": {}})
    run = runtime(adapter=x, settings=selected)
    token = run.engine.budget.reserve("x_post", 0.2, NOW)
    assert token is not None
    run.engine.budget.settle(token, 0.2, NOW)
    view = run.engine.budget.view(NOW)
    assert render_budget(view).endswith(ALLOWANCE_NOTE)
    assert "x_post" not in render_budget(view) and "$0.2000" not in render_budget(view)
    assert SYSTEM_NOTE in system_prompt({}, scope, selected)
    prompt = user_prompt(scope, NOW, selected.zone, view, {}, [], [], [], [], [], config=selected)
    assert "Reading costs" not in prompt and "reading costs" not in system_prompt({}, scope, selected)
    specs = {spec.name: spec for spec in run.engine.sessions.tools(scope)[0]}
    for spec in [*x.public_tools(), *x.conversation_tools()]:
        assert spec.price_usd is None and "$" not in spec.description
    for name, spec in specs.items():
        if name.startswith("x_") or name == "image_view":
            assert "$" not in spec.description and "About " not in spec.description
    assert "Image input tokens cost money on the next model call." in specs["image_view"].description
    assert "$" in specs["draw"].description and "Costs come from your allowance." in specs["draw"].description
    assert "Returned post IDs may be reposted in this round." in x.public_tools()[3].description
    assert "X does not provide message counts; you can read a few first." in x.public_tools()[-1].description


@pytest.mark.parametrize("old_price", [None, 0.2])
def test_tool_notices_suppress_hidden_new_and_old_prices(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_price: float | None) -> None:
    x, _, _ = platform(tmp_path / "credentials", monkeypatch, [])
    run = runtime(adapter=x)
    run.engine.lifecycle = Lifecycle(run.config, run.store, run.engine.sessions, tmp_path / "missing-updates.md")
    run.store.data.update(seen_version=__version__, tool_baseline={"main": {"x_post": old_price}, "dm": {}})
    text = run.engine.lifecycle.notice({})
    assert "Price changed" not in text
    for line in text.splitlines():
        if line.startswith("New (") and ": x_" in line:
            assert "Price:" not in line and "$" not in line
    assert "New (main): x_search" in text and "New (dm): x_dm_reply" in text
