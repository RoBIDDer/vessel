from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from tests.test_sessions import reply
from vessel.adapters.x.errors import XError
from vessel.config import InstanceConfig
from vessel.core.state import StateStore, write_json
from vessel.fakes import FakeAdapter
from vessel.http import TransportError
from vessel.types import ChatResult, Json, PollResult, ReconcileResult, Scope, ToolCall, ToolResult


def test_real_read_targets_can_be_reposted_and_invented_targets_are_denied(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), response({"data": [post()]}), response({"data": {"retweeted": True}})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[
        reply("x_repost", target_id="2000009"), reply("x_read_timeline", count=5), reply("x_repost", target_id="2000001"), ChatResult()])
    run.engine.run(NOW)
    assert len(transport.calls) == 3 and transport.body(2) == {"tweet_id": "2000001"}
    assert "Target is not present" in run.provider.calls[1][0][-1]["content"]


def test_missing_success_enters_pending_reconciliation(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), response({"data": {}})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    attempt = next(iter(run.store.data["attempts"].values()))
    assert attempt["status"] == "pending_reconciliation"
    assert run.engine.sessions.blocked_scope(Scope("main"))


@pytest.mark.parametrize("outcome", ["sent", "not_sent", "unknown", "exception"])
def test_core_recovery_age_cost_final_record_and_unblocking(runtime: RuntimeFactory, outcome: str) -> None:
    result = OSError("fictional error") if outcome == "exception" else ReconcileResult(outcome, "2000008", 0.02)
    platform = FakeAdapter(results=[OSError("simulated unknown write")], write_price=0.1, reconciliations=[result])
    run = runtime(adapter=platform, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    run.engine.sessions.recover(NOW + timedelta(seconds=119))
    assert not platform.reconciled
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert len(platform.reconciled) == 1
    spent = run.store.data["platform_spend"]["2026-12"]["spent"]
    assert float(spent["x_reconcile"]) == (0.1 if outcome == "exception" else 0.02)
    if outcome in {"sent", "not_sent"}:
        assert not run.store.data["attempts"] and not run.engine.sessions.blocked_scope(Scope("main"))
        assert float(spent["x_post"]) == 0.1
        records = [json.loads(line) for line in (run.ledger.root / "public/2026-12-04.jsonl").read_text(encoding="utf-8").splitlines()]
        payload = records[0]["payload"]
        if outcome == "sent":
            assert payload["result"] == "2000008" and payload["reconciled"] is True
            assert run.store.data["session_sent"]["main"] == 1
            assert run.store.data["completed_actions"]
            run.provider.script.extend([reply("x_post", text="example"), ChatResult()])
            run.engine.run(NOW + timedelta(minutes=10))
            assert len(platform.executed) == 1
        else:
            assert payload["delivered"] is False and payload["platform_says"] == "not found on X during reconciliation"
            assert not run.store.data["completed_actions"]
            assert run.store.data["session_sent"].get("main", 0) == 0
    else:
        assert run.engine.sessions.blocked_scope(Scope("main")) and "x_post" not in spent


def test_recovery_ignores_platform_shortfall_and_dry_run_skips(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    selected = replace(config, usd_per_month=0.15)
    platform = FakeAdapter(results=[OSError("simulated unknown")], write_price=0.1)
    run = runtime(settings=selected, adapter=platform, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert len(platform.reconciled) == 1 and run.store.data["attempts"]
    assert run.engine.budget.remaining(NOW) == run.engine.budget.limit
    write_json(run.store.path, run.store.data)
    dry = runtime(settings=selected, data_dir=run.data_dir, dry_run=True)
    before = run.store.path.read_bytes()
    dry.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert not dry.adapter.reconciled and run.store.path.read_bytes() == before


def test_attempting_migration_reconciles_and_new_state_defaults(runtime: RuntimeFactory) -> None:
    platform = FakeAdapter(results=[OSError("simulated crash")], reconciliations=[ReconcileResult("sent", "2000008", 0)])
    run = runtime(adapter=platform, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    next(iter(run.store.data["attempts"].values()))["status"] = "attempting"
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert not run.store.data["attempts"] and len(platform.reconciled) == 1
    old = run.store.data.copy()
    del old["adapter_data"]
    del old["platform_notices"]
    write_json(run.store.path, old)
    loaded = StateStore(run.data_dir)
    assert loaded.data["adapter_data"] == {} and loaded.data["platform_notices"] == []


def test_poll_ignores_allowance_and_persists_adapter_data(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    class LimitedAdapter(FakeAdapter):
        def poll(self, state: Json) -> PollResult:
            assert state["max_cost"] == float("inf") and state["data"] is self.data
            self.data["marker"] = "saved"
            return PollResult(cost_usd=0.01)

    platform = LimitedAdapter(poll_price=2)
    run = runtime(adapter=platform, settings=replace(config, usd_per_month=0.03))
    run.engine.run(NOW)
    assert StateStore(run.data_dir).data["adapter_data"]["x"] == {"marker": "saved"}
    assert run.engine.budget.remaining(NOW) == run.engine.budget.limit


def test_execute_and_reconcile_share_persistent_adapter_data_even_on_failure(runtime: RuntimeFactory) -> None:
    class StatefulAdapter(FakeAdapter):
        def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = float("inf")) -> ToolResult:
            assert max_cost == float("inf")
            self.data["executed"] = True
            raise OSError("simulated unknown result")

        def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
            assert self.data["executed"] is True
            self.data["reconciled"] = True
            raise OSError("simulated query failure")

    platform = StatefulAdapter()
    run = runtime(adapter=platform, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    assert StateStore(run.data_dir).data["adapter_data"]["x"] == {"executed": True}
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert StateStore(run.data_dir).data["adapter_data"]["x"] == {"executed": True, "reconciled": True}


def test_both_mentioned_context_ids_are_authorized_targets(runtime: RuntimeFactory, tmp_path: Path) -> None:
    original = post("2000001", referenced_tweets=[{"type": "replied_to", "id": "2000000"}, {"type": "quoted", "id": "1999999"}])
    transport = FakeTransport([response({"data": [original], "includes": {"tweets": [post("2000000"), post("1999999")]}}),
                               response({"data": {"retweeted": True}})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_repost", target_id="1999999"), ChatResult()])
    run.engine.run(NOW)
    assert len(transport.calls) == 2 and transport.body(1) == {"tweet_id": "1999999"}


@pytest.mark.parametrize("received_page", [False, True])
@pytest.mark.parametrize("uncertain", [False, True])
def test_core_poll_settles_reported_failure_cost(runtime: RuntimeFactory, tmp_path: Path,
                                               received_page: bool, uncertain: bool) -> None:
    replies = [response({"data": [post()], "meta": {"next_token": "page2"}})] if received_page else []
    failure = TransportError("simulated timeout") if uncertain else response({"detail": "rate limited"}, 429)
    transport = FakeTransport([*replies, failure])
    platform = adapter(tmp_path / "credentials", transport, poll={"mention_page_size": 5})
    run = runtime(adapter=platform)
    run.engine.run(NOW)
    budget = run.engine.budget.current(NOW)
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_poll"]) == pytest.approx((0.005 if received_page else 0) + (0.075 if uncertain else 0))
    assert not budget["reservations"] and "x" not in run.store.data["cursors"]


@pytest.mark.parametrize("name,count", [("x_read_timeline", 5), ("x_search", 10)])
def test_core_forbidden_read_cost_is_zero(runtime: RuntimeFactory, tmp_path: Path, name: str, count: int) -> None:
    transport = FakeTransport([response({}), response({"detail": "forbidden"}, 403)])
    args = {"count": count, **({"query": "example"} if name == "x_search" else {})}
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply(name, **args), ChatResult()])
    run.engine.run(NOW)
    budget = run.engine.budget.current(NOW)
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"][name]) == 0 and not budget["reservations"]
    assert not run.store.data["attempts"]


def test_repeated_reconciliation_http_failure_does_not_consume_budget(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), response({"detail": "write outcome unknown"}, 503),
                               *[response({"detail": "query unavailable"}, 503) for _ in range(3)]])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    baseline = run.engine.budget.remaining(NOW)
    for minute in (2, 12, 22):
        run.engine.sessions.recover(NOW + timedelta(minutes=minute))
        assert run.engine.budget.remaining(NOW) == baseline
        assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_reconcile"]) == 0
        assert run.engine.sessions.blocked_scope(Scope("main"))
    assert len(transport.calls) == 5 and len(run.engine.budget.current(NOW)["reservations"]) == 1


@pytest.mark.parametrize("cost", [None, 0.0, 0.02])
def test_core_reconciliation_exception_uses_cost_when_available(runtime: RuntimeFactory, cost: float | None) -> None:
    failure = XError(503, "simulated query failure", cost_usd=cost)
    platform = FakeAdapter(results=[OSError("simulated unknown write")], write_price=0.1, reconciliations=[failure])
    run = runtime(adapter=platform, script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_reconcile"]) == (0.1 if cost is None else cost)
    assert run.engine.sessions.blocked_scope(Scope("main"))
