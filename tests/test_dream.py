"""Dream scheduling, capture, maintenance, cancellation and wake integration."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import yaml

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes.dream import add_material, build_dream, completed
from tests.test_config import sample
from vessel import __version__
from vessel.config import ConfigError, DreamConfig, InstanceConfig, load_config
from vessel.core.dream import DreamMaterial, should_dream
from vessel.core.heartbeat import Heartbeat
from vessel.core.state import StateStore, atomic_write, initial_state, write_json
from vessel.memory.ov_sessions import SessionCapture, session_id
from vessel.types import ChatResult, Json, Scope, SessionRecord, ToolCall


def test_first_run_is_saved_without_dreaming(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    add_material(run)
    assert not should_dream(run.store, run.config, NOW, 180)
    assert StateStore(tmp_path).data["dream"]["last_at"] == NOW.isoformat()


@pytest.mark.parametrize("minutes,hours,expected", [(180, 1, True), (179, 1, False), (1, 24, True), (0, 24, True)])
def test_schedule_thresholds(tmp_path: Path, config: InstanceConfig, minutes: int, hours: int, expected: bool) -> None:
    run = build_dream(tmp_path, config)
    run.store.data["dream"]["last_at"] = (NOW - timedelta(hours=hours)).isoformat()
    add_material(run)
    assert should_dream(run.store, run.config, NOW, minutes) is expected


@pytest.mark.parametrize("mode", ["empty", "disabled", "dry-run", "local"])
def test_dream_disabled_or_without_material(tmp_path: Path, config: InstanceConfig, mode: str) -> None:
    run = build_dream(tmp_path, config, dry_run=mode == "dry-run")
    run.store.data["dream"]["last_at"] = (NOW - timedelta(days=1)).isoformat()
    if mode != "empty":
        add_material(run)
    settings = run.config
    if mode == "disabled":
        settings = replace(settings, dream=replace(settings.dream, enabled=False))
    if mode == "local":
        settings = replace(settings, memory={"kind": "local"})
    assert not should_dream(run.store, settings, NOW, 180)
    if mode == "dry-run":
        assert not list(tmp_path.iterdir())


def test_dry_run_does_not_initialize_last_at(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config, dry_run=True)
    run.store.data["dream"]["pending"] = ["personal"]
    assert not should_dream(run.store, run.config, NOW, 180)
    run.dreamer.run(NOW)
    assert run.store.data["dream"]["last_at"] is None
    assert not run.transport.calls and not list(tmp_path.iterdir())


def test_successful_personal_captures_only_are_pending(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    writer = SessionCapture(run.client, run.store, "example", config.zone)
    records = [SessionRecord(kind, [{"role": "user", "parts": [{"type": "text", "text": "hello"}]}], "x", "1000002")
               for kind in ("main", "public", "dm")]
    writer.sync(records + records, NOW)
    expected = [session_id("example", record, NOW, config.zone) for record in records[1:]]
    assert run.store.data["dream"]["pending"] == expected
    assert StateStore(tmp_path).data["dream"]["pending"] == expected
    writer.sync([records[-1]], NOW - timedelta(days=31))
    assert len(run.store.data["dream"]["pending"]) == 3


def test_failed_capture_is_not_pending(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    record = SessionRecord("dm", [{"role": "user", "parts": []}], "x", "1000002")
    identity = session_id("example", record, NOW, config.zone)
    run.transport.failures[("POST", f"sessions/{identity}/messages/batch")] = 1
    SessionCapture(run.client, run.store, "example", config.zone).sync([record], NOW)
    assert run.store.data["dream"]["pending"] == []


def test_commits_move_pending_and_skip_active_sessions(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    dream = run.store.data["dream"]
    dream["pending"] = ["old-month", "already-running"]
    dream["tasks"]["active"] = {"session_id": "already-running", "committed_at": NOW.isoformat()}
    run.transport.sessions["old-month"] = {"messages": []}
    run.transport.tasks["active"] = {"status": "running"}
    run.dreamer.run(NOW)
    assert dream["pending"] == ["already-running"]
    assert dream["tasks"]["task-1"]["session_id"] == "old-month"
    assert len(dream["tasks"]) == 2
    commits = [call for call in run.transport.calls if urlsplit(call[1]).path.endswith("/commit")]
    assert len(commits) == 1
    run.dreamer.run(NOW)
    assert len([call for call in run.transport.calls if urlsplit(call[1]).path.endswith("/commit")]) == 1


def test_failed_commit_advances_last_at_and_waits_for_next_normal_dream(tmp_path: Path,
                                                                     config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    run.store.data["dream"]["last_at"] = (NOW - timedelta(days=1)).isoformat()
    run.store.data["dream"]["pending"] = ["missing-session"]
    add_material(run)
    assert should_dream(run.store, run.config, NOW, 10)
    run.dreamer.run(NOW)
    saved = StateStore(tmp_path).data["dream"]
    assert saved["last_at"] == NOW.isoformat()
    assert saved["pending"] == ["missing-session"]
    assert len(run.provider.calls) == 1
    assert not run.material.read()

    # New experiences must not turn a persistent commit failure into a dream every wake.
    add_material(run, "next wake")
    later = NOW + timedelta(hours=1)
    if should_dream(run.store, run.config, later, 10):
        run.dreamer.run(later)
    assert len(run.provider.calls) == 1
    commits = [call for call in run.transport.calls if urlsplit(call[1]).path.endswith("/commit")]
    assert len(commits) == 1
    assert run.store.data["dream"]["pending"] == ["missing-session"]
    assert run.material.read()
    assert should_dream(run.store, run.config, later, 180)
    assert should_dream(run.store, run.config, NOW + timedelta(hours=24), 10)


def queue_task(run: SimpleNamespace, identity: str, result: Json | None, session: str = "personal") -> None:
    run.store.data["dream"]["tasks"][identity] = {"session_id": session, "committed_at": NOW.isoformat()}
    run.transport.tasks[identity] = result


def test_cumulative_delta_reset_and_large_maintenance_only(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    run.store.data["dream"]["usage"]["personal"] = {"llm_in": 100, "llm_out": 50, "embedding": 10}
    queue_task(run, "one", completed(150, 70, 15))
    before = deepcopy(run.budget.view(NOW))
    run.dreamer.run(NOW)
    entries = run.store.data["maintenance"]["2026-12"]
    assert Decimal(entries[-1]["usd"]) == Decimal("0.000185")
    assert run.budget.view(NOW) == before
    assert not run.store.data["dream"]["tasks"]
    queue_task(run, "reset", completed(10, 2, 1))
    run.dreamer.run(NOW)
    assert Decimal(entries[-1]["usd"]) == Decimal("0.000029")
    queue_task(run, "large", completed(100000000, 100000000, 0))
    run.dreamer.run(NOW)
    assert Decimal(entries[-1]["usd"]) > 5
    assert run.budget.view(NOW) == before
    assert all(item["category"] == "dream_impressions" for item in entries)


@pytest.mark.parametrize("result", [None, {"status": "failed"}])
def test_expired_and_failed_tasks_are_estimated_once(tmp_path: Path, config: InstanceConfig, result: Json | None) -> None:
    run = build_dream(tmp_path, config)
    queue_task(run, "old", result)
    run.dreamer.run(NOW)
    run.dreamer.run(NOW)
    assert len(run.store.data["maintenance"]["2026-12"]) == 1
    assert Decimal(run.store.data["maintenance"]["2026-12"][0]["usd"]) == Decimal("0.02")


def test_task_wait_has_one_shared_deadline_and_retries_next_dream(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    run.dreamer.config = replace(run.config, dream=replace(run.config.dream, task_wait_seconds=2))
    ticks = [0.0]
    run.dreamer.monotonic = lambda: ticks[0]
    run.dreamer.sleep = lambda duration: ticks.__setitem__(0, ticks[0] + duration)
    queue_task(run, "waiting", {"status": "running"})
    queue_task(run, "finished", {"status": "running"}, "other")
    run.transport.task_script["finished"] = [{"status": "running"}, completed()]
    run.dreamer.run(NOW)
    assert ticks[0] == 2
    assert list(run.store.data["dream"]["tasks"]) == ["waiting"]
    run.transport.tasks["waiting"] = completed()
    run.dreamer.run(NOW)
    assert not run.store.data["dream"]["tasks"]


@pytest.mark.parametrize("stop_at", ["impressions", "tasks", "habits"])
def test_stop_between_steps_preserves_unfinished_work(tmp_path: Path, config: InstanceConfig, stop_at: str) -> None:
    stopped = [False]
    run = build_dream(tmp_path, config, should_stop=lambda: stopped[0])
    add_material(run)
    run.store.data["dream"]["pending"] = ["personal"]
    run.transport.sessions["personal"] = {"messages": []}
    if stop_at == "impressions":
        original = run.client.commit_session

        def commit(identity: str) -> str:
            task = original(identity)
            stopped[0] = True
            return task

        run.client.commit_session = commit
    elif stop_at == "tasks":
        original_task = run.client.task_status

        def task(identity: str, *, timeout: float | None = None) -> Json | None:
            result = original_task(identity, timeout=timeout)
            stopped[0] = True
            return result

        run.client.task_status = task
    else:
        run.provider.before_chat = lambda: stopped.__setitem__(0, True)
    run.dreamer.run(NOW)
    assert run.store.data["dream"]["last_at"] is None
    assert bool(run.material.read()) is (stop_at != "habits")
    assert bool(run.provider.calls) is (stop_at == "habits")
    assert run.store.data["dream"]["tasks"]


def test_stop_after_failed_commit_keeps_previous_last_at(tmp_path: Path, config: InstanceConfig) -> None:
    stopped = [False]
    run = build_dream(tmp_path, config, should_stop=lambda: stopped[0])
    previous = (NOW - timedelta(days=1)).isoformat()
    run.store.data["dream"]["last_at"] = previous
    run.store.data["dream"]["pending"] = ["missing-session"]
    add_material(run)

    def commit(identity: str) -> str:
        stopped[0] = True
        raise RuntimeError("Simulated commit failure")

    run.client.commit_session = commit
    run.dreamer.run(NOW)
    saved = StateStore(tmp_path).data["dream"]
    assert saved["last_at"] == previous
    assert saved["pending"] == ["missing-session"]
    assert run.material.read() and not run.provider.calls


@pytest.mark.parametrize("step", ["impressions", "tasks", "habits"])
def test_step_failures_are_sanitized_and_do_not_escape(tmp_path: Path, config: InstanceConfig,
                                                    caplog: pytest.LogCaptureFixture, step: str) -> None:
    run = build_dream(tmp_path, config)
    add_material(run)
    if step == "impressions":
        run.store.data["dream"]["pending"] = ["missing-session"]
    elif step == "tasks":
        queue_task(run, "bad", {"status": "completed", "token_usage": "malformed"})
    else:
        run.provider.script.clear()
        run.provider.script.append(RuntimeError("secret-marker"))
    with caplog.at_level("INFO"):
        run.dreamer.run(NOW)
    assert f"action=dream_failed step={step}" in caplog.text
    assert "action=dream impressions=" in caplog.text
    assert "secret-marker" not in caplog.text
    assert run.store.data["dream"]["last_at"] == NOW.isoformat()
    saved = StateStore(tmp_path).data["dream"]
    assert saved["last_at"] == NOW.isoformat()
    if step == "impressions":
        assert saved["pending"] == ["missing-session"]
    elif step == "tasks":
        assert "bad" in saved["tasks"]
    if step == "habits":
        assert run.material.read()
    else:
        assert run.provider.calls


def test_material_records_both_scopes_truncation_and_sequence(tmp_path: Path) -> None:
    store = StateStore(tmp_path)
    material = DreamMaterial(store)
    records = [{"role": "user", "content": "prompt-marker"},
               {"role": "assistant", "content": "reply", "tool_calls": [{"id": "t", "name": "lookup", "arguments": {"q": "a" * 400}}]},
               {"role": "tool", "tool_call_id": "t", "content": json.dumps({"error": True, "data": "r" * 400})}]
    for scope in (Scope("main"), Scope("dm", "x", "c", "1000002")):
        material.append(scope, [{"text": "m" * 400}], records, NOW, "planned", 2)
    saved = material.read()
    assert [item["kind"] for item in saved] == ["main", "dm"]
    assert saved[1]["person"] == "x:1000002"
    assert saved[0]["messages"] == ["m" * 300]
    assert saved[0]["replies"] == ["reply"]
    tool = saved[0]["tools"][0]
    assert tool["success"] is False and len(tool["arguments"]) == len(tool["result"]) == 300
    assert "prompt-marker" not in material.path.read_text(encoding="utf-8")
    material.discard(2)
    material = DreamMaterial(StateStore(tmp_path))
    material.append(Scope("main"), [], [], NOW, "default", 0)
    assert material.read()[0]["seq"] == 3
    if os.name != "nt":
        assert material.path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("existing_count", [999, 1000, 1007])
def test_material_retains_latest_1000_records_and_logs_trim(tmp_path: Path, config: InstanceConfig,
                                                         caplog: pytest.LogCaptureFixture, existing_count: int) -> None:
    run = build_dream(tmp_path, config)
    add_material(run)
    template = run.material.read()[0]
    # Seed a legacy backlog without thousands of unrelated state-file writes.
    atomic_write(run.material.path, "".join(json.dumps({**template, "seq": seq, "messages": [f"experience-{seq}"]}) + "\n"
                                           for seq in range(1, existing_count + 1)))
    with caplog.at_level("INFO"):
        add_material(run, "latest experience")
    saved = run.material.read()
    assert len(saved) == 1000
    assert [item["seq"] for item in saved] == list(range(existing_count - 998, existing_count + 2))
    assert saved[0]["messages"] == [f"experience-{existing_count - 998}"]
    assert saved[-1]["messages"] == ["latest experience"]
    assert StateStore(tmp_path).data["dream"]["next_material"] == existing_count + 2
    logs = [record.getMessage() for record in caplog.records if record.getMessage().startswith("action=dream_material_trimmed")]
    trimmed = existing_count + 1 - 1000
    assert logs == ([f"action=dream_material_trimmed count={trimmed}"] if trimmed else [])

    # Reloading and clearing a trimmed file must not reuse discarded sequence numbers.
    material = DreamMaterial(StateStore(tmp_path))
    material.discard(existing_count + 1)
    material.append(Scope("main"), [], [], NOW, "default", 0)
    assert material.read()[0]["seq"] == existing_count + 2
    if os.name != "nt":
        assert material.path.stat().st_mode & 0o777 == 0o600


def test_local_enabled_has_no_intuition_or_dream(runtime: RuntimeFactory, config: InstanceConfig,
                                               caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("INFO"):
        run = runtime(settings=replace(config, dream=DreamConfig(enabled=True)))
        run.engine.run(NOW)
    assert "action=dream_unavailable reason=local_memory" in caplog.text
    assert run.engine.dreamer is None
    assert all("## Intuition" not in message["content"] for messages, _, _ in run.provider.calls for message in messages)
    assert not (run.data_dir / "dream_material.jsonl").exists()


@pytest.mark.parametrize("minutes,sleep,hours,expected", [
    (None, True, 1, False), (10, True, 1, False), (180, True, 1, True),
    (360, False, 23, False), (360, False, 24, True),
])
def test_heartbeat_uses_this_main_sessions_plan(runtime: RuntimeFactory, tmp_path: Path,
                                              config: InstanceConfig, minutes: int | None,
                                              sleep: bool, hours: int, expected: bool) -> None:
    dream = build_dream(tmp_path / "remote", config)
    args = {"minutes": minutes} if sleep else {"minutes": minutes, "sleep": False}
    script = [ChatResult(tool_calls=(ToolCall("wake", "next_wake", args),)), ChatResult()] if minutes else [ChatResult()]
    run = runtime(settings=dream.config, script=script)
    run.engine.capture = SessionCapture(dream.client, run.store, "example", config.zone)
    dream.dreamer.store = run.store
    dream.dreamer.material = DreamMaterial(run.store)
    dream.dreamer.journal = run.store.path.parent / "dream_habits_pending.json"
    calls: list[object] = []
    dream.dreamer.run = lambda now: calls.append(now)
    run.engine.dreamer = dream.dreamer
    run.store.data["dream"]["last_at"] = (NOW - timedelta(hours=hours)).isoformat()
    # A stale interval must not be mistaken for this wake's decision.
    run.store.data["schedule"] = {"minutes": 500}
    run.engine.run(NOW)
    assert bool(calls) is expected
    assert run.engine.planned_minutes == ((minutes or 0) if sleep else 0)
    if not sleep:
        assert run.store.data["schedule"]["minutes"] == 360 and run.store.data["schedule"]["sleep"] is False
    assert DreamMaterial(run.store).read()[0]["kind"] == "main"


def test_legacy_state_and_version(tmp_path: Path) -> None:
    import tomllib

    state = initial_state()
    del state["dream"]
    write_json(tmp_path / "state.json", state)
    assert StateStore(tmp_path).data["dream"] == initial_state()["dream"]
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == __version__ == "0.23.0"
    assert "## 0.8.0\n" in (ROOT / "UPDATES.md").read_text(encoding="utf-8")


def test_heartbeat_records_dm_and_main_then_syncs_dreams_and_mirrors(runtime: RuntimeFactory, tmp_path: Path,
                                                                 config: InstanceConfig) -> None:
    remote = build_dream(tmp_path / "remote", config)
    script = [ChatResult(tool_calls=(ToolCall("wake", "next_wake", {"minutes": 180}),), cost_usd=0),
              ChatResult("main response", cost_usd=0), ChatResult("private response", cost_usd=0),
              ChatResult('{"add":[]}', cost_usd=0.2)]
    run = runtime(settings=remote.config, events=(event(kind="dm"),), script=script)
    capture = SessionCapture(remote.client, run.store, "example", config.zone)
    order: list[str] = []
    snapshots: list[Json] = []

    def mirror(now: datetime) -> None:
        order.append("mirror")
        snapshots.append(deepcopy(run.store.data["dream"]))

    engine = Heartbeat(remote.config, run.store, run.provider, {"x": run.adapter}, run.memory, run.ledger,
                       capture=capture, mirror=SimpleNamespace(sync=mirror), clock=lambda: NOW)
    sync = capture.sync

    def capture_sync(records: list[SessionRecord], now: datetime) -> None:
        order.append("capture")
        sync(records, now)

    capture.sync = capture_sync
    flush = run.memory.flush

    def memory_flush() -> None:
        order.append("flush")
        flush()

    run.memory.flush = memory_flush
    assert engine.dreamer is not None
    original = engine.dreamer.run

    def dream(now: datetime) -> None:
        order.append("dream")
        original(now)

    engine.dreamer.run = dream
    run.store.data["dream"]["last_at"] = (NOW - timedelta(hours=1)).isoformat()
    limits = engine.run(NOW)
    # The first flush is the wake-start retry of unconfirmed memory writes.
    assert limits.main_completed and order == ["flush", "capture", "flush", "mirror", "dream", "mirror"]
    assert snapshots[0]["pending"] and not snapshots[1]["pending"] and snapshots[1]["tasks"]
    payload = json.loads(run.provider.calls[-1][0][1]["content"])
    material = payload["recent_experiences_newest_first"]
    assert '"kind": "main"' in material and '"kind": "dm"' in material
    assert "private response" in material and "main response" in material
    assert "## Now" not in material and not DreamMaterial(run.store).read()


def test_dream_failure_does_not_fail_completed_heartbeat(runtime: RuntimeFactory, tmp_path: Path,
                                                       config: InstanceConfig, caplog: pytest.LogCaptureFixture) -> None:
    remote = build_dream(tmp_path / "remote", config)
    run = runtime(settings=remote.config, script=[ChatResult("awake", cost_usd=0),
                                                ChatResult("invalid dream JSON", cost_usd=0.1)])
    capture = SessionCapture(remote.client, run.store, "example", config.zone)
    engine = Heartbeat(remote.config, run.store, run.provider, {"x": run.adapter}, run.memory, run.ledger,
                       capture=capture, clock=lambda: NOW)
    previous = (NOW - timedelta(days=1)).isoformat()
    run.store.data["dream"]["last_at"] = previous
    with caplog.at_level("INFO"):
        result = engine.run(NOW)
    assert result.main_completed and "action=dream_failed step=habits" in caplog.text
    assert run.store.data["dream"]["last_at"] == NOW.isoformat()
    assert DreamMaterial(run.store).read()
    assert "reason=completed" in caplog.text


@pytest.mark.parametrize("patch", [{"enabled": 1}, {"material_limit": True}, {"material_limit": 0},
    {"max_tokens": True}, {"max_tokens": 0}, {"max_tokens": -1}, {"max_tokens": 8192.0},
    {"max_tokens": "8192"}, {"max_tokens": None},
    {"deep_sleep_minutes": "180"}, {"max_gap_hours": -1}, {"task_wait_seconds": -1},
    {"impression_prices": {"in_per_mtok": "0.2"}}, {"impression_prices": {"extra": 1}}, {"extra": True}])
def test_dream_config_rejects_invalid_types_and_keys(patch: Json) -> None:
    data = sample()
    data["dream"] = patch
    with pytest.raises(ConfigError):
        load_config(text=yaml.safe_dump(data))


def test_dream_config_defaults_and_overrides() -> None:
    data = sample()
    defaults = load_config(text=yaml.safe_dump(data)).dream
    assert not defaults.enabled and defaults.max_tokens == 8192
    data["dream"] = {"enabled": True, "task_wait_seconds": 0, "impression_prices": {"in_per_mtok": 0.2}}
    settings = load_config(text=yaml.safe_dump(data))
    assert settings.dream.deep_sleep_minutes == 180 and settings.dream.max_gap_hours == 24
    assert settings.dream.material_limit == 30000 and settings.dream.estimate_per_commit_usd == 0.02
    assert settings.dream.max_tokens == 8192
    assert settings.dream.impression_prices["in_per_mtok"] == 0.2
    data["dream"]["max_tokens"] = 16384
    assert load_config(text=yaml.safe_dump(data)).dream.max_tokens == 16384
