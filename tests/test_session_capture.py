"""Monthly captures, durable retry queues and end-of-wake hooks over fake HTTP."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes.openviking import OpenVikingTransport
from tests.test_instance_store import ROOT_URI, SETTINGS, mirrored_state, source
from tests.test_schedule import plan
from tests.test_sessions import reply
from vessel.__main__ import run_loop
from vessel.core.schedule import Wake
from vessel.core.state import StateStore
from vessel.instance_store import StateMirror
from vessel.memory.ov_sessions import SessionCapture, capture_messages, session_id
from vessel.memory.openviking import OpenVikingClient
from vessel.types import ChatResult, Scope, SessionRecord


def capture(transport: OpenVikingTransport, store: StateStore) -> SessionCapture:
    return SessionCapture(OpenVikingClient(SETTINGS, "fictional-ov-key", transport), store, "Example.Name", ZoneInfo("Asia/Shanghai"))


def messages(text: str = "example") -> list[dict]:
    return [{"role": "user", "content": text}, {"role": "assistant", "content": "done", "provider_state": {"opaque": "not-captured"}}]


def record(text: str = "example") -> SessionRecord:
    return SessionRecord("main", capture_messages(messages(text)))


def test_monthly_ids_use_instance_timezone_and_scope() -> None:
    now = NOW.replace(day=31, month=12, hour=18)
    zone = ZoneInfo("Asia/Shanghai")
    assert session_id("Example.Name", record(), now, zone) == "vessel-example-name-main-2027-01"
    for kind in ("public", "dm"):
        assert session_id("Example.Name", SessionRecord(kind, [], "x", "1000002"), now, zone) == f"vessel-example-name-x-1000002-{kind}-2027-01"


def test_capture_parts_include_results_but_no_system_or_provider_state() -> None:
    records = [{"role": "system", "content": "system-marker"},
               {"role": "user", "content": "user-marker"},
               {"role": "assistant", "content": "assistant-marker", "provider_state": {"private": "opaque-marker"},
                "tool_calls": [{"id": "ok", "name": "next_wake", "arguments": {"minutes": 2}},
                               {"id": "bad", "name": "memory_read", "arguments": {"path": "runtime/state.json"}}]},
               {"role": "tool", "tool_call_id": "ok", "content": '{"data":"scheduled","error":false}'},
               {"role": "tool", "tool_call_id": "bad", "content": '{"data":"denied","error":true}'}]
    result = capture_messages(records)
    assert [message["role"] for message in result] == ["user", "assistant"]
    parts = result[1]["parts"]
    assert parts[0] == {"type": "text", "text": "assistant-marker"}
    assert parts[1] == {"type": "tool", "tool_id": "ok", "tool_name": "next_wake", "tool_input": {"minutes": 2},
                        "tool_status": "completed", "tool_output": '{"data":"scheduled","error":false}'}
    assert parts[2]["tool_status"] == "error"
    assert all(marker not in json.dumps(result) for marker in ("opaque-marker", "system-marker", "provider_state"))


def test_first_capture_disables_and_verifies_auto_policy_and_never_commits(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    writer.sync([record()], NOW)
    identity = "vessel-example-name-main-2026-12"
    assert store.data["ov_sessions_ready"] == [identity]
    assert transport.sessions[identity]["config"]["auto_commit_policy"] is None
    assert len(transport.sessions[identity]["messages"]) == 2
    paths = [(call[0], urlsplit(call[1]).path) for call in transport.calls]
    assert paths == [("GET", f"/api/v1/sessions/{identity}"), ("POST", "/api/v1/sessions"),
                     ("GET", f"/api/v1/sessions/{identity}"),
                     ("POST", f"/api/v1/sessions/{identity}/messages/batch")]
    assert "auto_create=false" in transport.calls[0][1]
    assert not any("commit" in call[1] for call in transport.calls)
    transport.calls.clear()
    writer.sync([record()], NOW)
    assert len(transport.calls) == 1 and transport.calls[0][1].endswith("messages/batch")


def test_unconfirmed_policy_drops_without_sending(tmp_path: Path,
                                                 caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport()
    transport.policy_sticks = False
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    writer.sync([record()], NOW)
    identity = "vessel-example-name-main-2026-12"
    assert not transport.sessions[identity]["messages"] and not store.data["ov_sessions_ready"]
    assert writer.path.read_bytes() == b""
    assert "action=capture_session_mismatch" in caplog.text
    if os.name != "nt":
        assert writer.path.stat().st_mode & 0o777 == 0o600
    writer.sync([], NOW + timedelta(minutes=10))
    assert not transport.sessions[identity]["messages"]
    assert not any("commit" in call[1] for call in transport.calls)


def test_batch_failure_persists_and_replays_before_new_capture(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    identity = "vessel-example-name-main-2026-12"
    transport.failures[("POST", f"sessions/{identity}/messages/batch")] = 1
    store = StateStore(tmp_path)
    writer = capture(transport, store)
    writer.sync([record("first")], NOW)
    assert writer.path.read_bytes()
    capture(transport, StateStore(tmp_path)).sync([record("second")], NOW)
    result = transport.sessions[identity]["messages"]
    assert [message["parts"][0]["text"] for message in result if message["role"] == "user"] == ["first", "second"]
    assert writer.path.read_bytes() == b""


def test_batches_are_capped_at_one_hundred(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    writer = capture(transport, StateStore(tmp_path))
    writer.sync([SessionRecord("main", capture_messages([{"role": "assistant", "content": str(index)} for index in range(205)]))], NOW)
    batches = [json.loads(call[3])["messages"] for call in transport.calls if call[1].endswith("messages/batch")]
    assert [len(batch) for batch in batches] == [100, 100, 5]


def test_queue_drops_oldest_over_two_thousand(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport()
    transport.failures[("GET", "sessions/vessel-example-name-main-2026-12")] = 1
    writer = capture(transport, StateStore(tmp_path))
    writer.sync([SessionRecord("main", capture_messages([{"role": "assistant", "content": str(index)} for index in range(2005)]))], NOW)
    queued = [json.loads(line) for line in writer.path.read_text(encoding="utf-8").splitlines()]
    assert len(queued) == 2000 and queued[0]["message"]["parts"][0]["text"] == "5"
    assert "action=capture_dropped count=5" in caplog.text


def test_ready_ids_keep_only_recent_three_local_months(tmp_path: Path) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    current = "vessel-example-name-main-2026-12"
    store.data["ov_sessions_ready"] = ["vessel-example-name-main-2026-09", "vessel-example-name-main-2026-10",
                                       "vessel-example-name-main-2026-11", current]
    transport.sessions[current] = {"config": {"auto_commit_policy": None,
                                            "memory_policy": {"self": {"enabled": False}, "peer": {"enabled": False}}}, "messages": []}
    capture(transport, store).sync([record()], NOW)
    assert store.data["ov_sessions_ready"] == ["vessel-example-name-main-2026-10", "vessel-example-name-main-2026-11", current]


def test_capture_prompt_uses_paths_without_memory_body(runtime: RuntimeFactory) -> None:
    transport = OpenVikingTransport()
    run = runtime(script=[reply("memory_read", path="runtime/state.json"), ChatResult()])
    run.backend.contents["public/yearly/2025.md"] = "memory-body-marker"
    run.engine.capture = capture(transport, run.store)
    run.engine.run(NOW)
    identity = "vessel-example-name-main-2026-12"
    records = transport.sessions[identity]["messages"]
    text = records[0]["parts"][0]["text"]
    assert "public/yearly/2025.md" in text and "memory-body-marker" not in text
    assert "memory-body-marker" in run.provider.calls[0][0][1]["content"]
    assert records[1]["parts"][0]["tool_status"] == "error"


@pytest.mark.parametrize("kind", ["planned", "error", "normal", "stop"])
def test_all_wake_endings_mirror_state(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    run = runtime()
    transport = OpenVikingTransport()
    run.engine.mirror = StateMirror(source(transport), run.store, run.config)
    run.engine.mirror.start(NOW)
    run.engine.capture = capture(transport, run.store)
    wake = None
    if kind == "planned":
        saved = plan(run)
        wake = Wake(NOW, "planned", saved)
    if kind == "error":
        def fail() -> None:
            raise OSError("fictional-storage-error")
        monkeypatch.setattr(run.memory, "retry_dirty", fail)
        with pytest.raises(OSError):
            run.engine.run(NOW)
    elif kind == "stop":
        run.engine.stop(NOW)
    else:
        run.engine.run(NOW, wake)
    state = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
    assert state["host"] == run.engine.mirror.host
    if kind != "stop":
        assert state["last_alive"] == NOW.isoformat()
    else:
        assert state["stopped_at"] == NOW.isoformat()
    assert bool(transport.sessions) == (kind in {"normal", "planned"})


def test_runtime_takeover_stops_loop_before_second_wake(runtime: RuntimeFactory) -> None:
    run = runtime()
    transport = OpenVikingTransport()
    mirror = StateMirror(source(transport), run.store, run.config)
    mirror.start(NOW)
    mirror.sync(NOW)
    run.engine.mirror = mirror

    def takeover() -> None:
        state = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
        state.update(host="other-host", mirrored_at=(NOW + timedelta(seconds=1)).isoformat())
        transport.files[ROOT_URI + "runtime/state.json"] = json.dumps(state)

    run.provider.before_chat = takeover
    assert run_loop(run.engine, clock=lambda: NOW, sleep=lambda seconds: pytest.fail("Should stop")) == 0
    assert run.engine.taken_over and len(run.provider.calls) == 1 and len(run.adapter.polled) == 1
    assert json.loads(transport.files[ROOT_URI + "runtime/state.json"])["host"] == "other-host"


def test_startup_mirrors_same_host_restart_before_future_wake(runtime: RuntimeFactory) -> None:
    run = runtime()
    saved = plan(run, minutes=1440)
    run.store.data.update(schedule_pending=False, last_alive=(NOW - timedelta(minutes=2)).isoformat(),
                          stopped_at=(NOW - timedelta(minutes=1)).isoformat())
    run.store.save()
    transport = OpenVikingTransport()
    mirror = StateMirror(source(transport), run.store, run.config)
    transport.files[ROOT_URI + "runtime/state.json"] = json.dumps({
        **run.store.data, "host": mirror.host, "mirrored_at": (NOW - timedelta(minutes=1)).isoformat()})
    mirror.start(NOW)
    run.engine.mirror = mirror
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert not run.provider.calls and not run.adapter.polled
        state = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
        assert state["host"] == mirror.host and state["stopped_at"] is None
        assert state["schedule"] == saved and not state["schedule_pending"]
        assert state["mirrored_at"] == NOW.isoformat()
        sleeps.append(seconds)

    assert run_loop(run.engine, clock=lambda: NOW, sleep=sleep, should_stop=lambda: bool(sleeps)) == 0
    assert sleeps == [60] and not run.provider.calls and not run.adapter.polled


def test_startup_claim_blocks_third_host_before_future_wake(runtime: RuntimeFactory, tmp_path: Path) -> None:
    run = runtime()
    saved = plan(run, minutes=1440)
    remote = mirrored_state(schedule=saved, schedule_pending=False,
                            last_alive=(NOW - timedelta(minutes=2)).isoformat(),
                            stopped_at=(NOW - timedelta(minutes=1)).isoformat(),
                            mirrored_at=(NOW - timedelta(minutes=1)).isoformat())
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": json.dumps(remote)})
    mirror = StateMirror(source(transport), run.store, run.config)
    mirror.start(NOW)
    run.engine.mirror = mirror
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert not run.provider.calls and not run.adapter.polled
        state = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
        assert state["host"] == mirror.host and state["host"] != remote["host"]
        assert state["stopped_at"] is None and state["schedule"] == saved
        assert state["mirrored_at"] == NOW.isoformat()
        contender = StateMirror(source(transport), StateStore(tmp_path / "third-host"), run.config)
        with pytest.raises(RuntimeError, match="--takeover"):
            contender.start(NOW + timedelta(seconds=1))
        assert json.loads(transport.files[ROOT_URI + "runtime/state.json"]) == state
        sleeps.append(seconds)

    assert run_loop(run.engine, clock=lambda: NOW, sleep=sleep, should_stop=lambda: bool(sleeps)) == 0
    assert sleeps == [60] and not run.provider.calls and not run.adapter.polled


def test_dry_run_startup_preserves_mirror_before_future_wake(runtime: RuntimeFactory) -> None:
    run = runtime(dry_run=True)
    saved = plan(run, minutes=1440)
    original = json.dumps(mirrored_state(schedule=saved, schedule_pending=False,
                                       stopped_at=(NOW - timedelta(minutes=1)).isoformat()))
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": original})
    mirror = StateMirror(source(transport), run.store, run.config)
    mirror.start(NOW)
    run.engine.mirror = mirror
    run.engine.capture = capture(transport, run.store)
    assert all(call[0] == "GET" for call in transport.calls)
    transport.calls.clear()
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert not transport.calls and not run.provider.calls and not run.adapter.polled
        assert transport.files[ROOT_URI + "runtime/state.json"] == original
        assert not run.data_dir.exists()
        sleeps.append(seconds)

    assert run_loop(run.engine, clock=lambda: NOW, sleep=sleep, should_stop=lambda: bool(sleeps)) == 0
    assert sleeps == [60] and not transport.calls and not run.data_dir.exists()
    assert transport.files[ROOT_URI + "runtime/state.json"] == original


def test_dry_run_skips_capture_and_mirror_entirely(runtime: RuntimeFactory) -> None:
    run = runtime(dry_run=True)
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.mirror = StateMirror(source(transport), run.store, run.config)
    run.engine.run(NOW)
    assert not transport.calls and not run.data_dir.exists()


def test_sync_failures_do_not_prevent_other_hook_or_main_completion(runtime: RuntimeFactory,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime()
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.mirror = StateMirror(source(transport), run.store, run.config)

    def fail(*args: object) -> None:
        raise OSError("fictional-queue-failure")

    monkeypatch.setattr(run.engine.capture, "sync", fail)
    result = run.engine.run(NOW)
    assert result.main_completed and ROOT_URI + "runtime/state.json" in transport.files
