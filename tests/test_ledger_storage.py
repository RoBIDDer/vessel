from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
import multiprocessing
from multiprocessing.connection import Connection
import os
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeAdapter, FakeMemory, FakeProvider
from vessel.config import InstanceConfig
from vessel.core.heartbeat import event_data, event_key
from vessel.core.state import DataLock, StateStore, atomic_write, write_json
from vessel.memory.cache import CachedMemory
from vessel.memory.local import LocalMemory
from vessel.types import ChatResult, MemoryHit, PollResult, ToolCall


def test_inbound_is_durable_before_provider_sees_it(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(text="archive-first-marker"),))
    observed: list[tuple[list[dict], list[dict]]] = []

    def before_chat() -> None:
        files = list(run.ledger.root.rglob("*.jsonl"))
        records = [json.loads(line) for path in files for line in path.read_text(encoding="utf-8").splitlines()]
        observed.append((records, StateStore(run.data_dir).data["pending"]))

    run.provider.before_chat = before_chat
    run.engine.run(NOW)
    assert len(observed) == 1
    records, pending = observed[0]
    assert len(records) == 1
    assert records[0]["payload"]["text"] == "archive-first-marker"
    assert records[0]["direction"] == "in"
    assert pending


def test_event_deduplication_and_partial_pagination(runtime: RuntimeFactory) -> None:
    item = event()
    adapter = FakeAdapter(polls=[PollResult((item,), "new", {"next_page": "page2"}, False),
                                PollResult((item,), "new", {}, True)])
    run = runtime(adapter=adapter)
    run.store.data["cursors"]["x"] = "old"
    run.engine.run(NOW)
    assert run.store.data["cursors"]["x"] == "old"
    assert run.store.data["poll_progress"]["x"] == {"next_page": "page2"}
    run.engine.run(NOW + timedelta(minutes=10))
    assert adapter.polled[1] == {"cursor": "old", "progress": {"next_page": "page2"}, "max_cost": float("inf"), "data": {}, "streams": None}
    assert run.store.data["cursors"]["x"] == "new"
    assert run.store.data["poll_progress"]["x"] == {}
    assert len(next(run.ledger.root.rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()) == 1
    assert len(run.store.data["seen"]) == 1
    assert run.store.data["seen"][event_key(event_data(item))] == NOW.isoformat()


def test_retry_then_recovery_then_poll_then_provider(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime(backend=FakeMemory(unconfirmed=1))
    run.memory.write("public/pending.md", "example")
    run.memory.flush()
    order: list[str] = []
    push = run.backend.write
    recover = run.engine.sessions.recover
    poll = run.adapter.poll

    def observed_write(path: str, text: str) -> bool:
        order.append("retry")
        return push(path, text)

    def observed_recover(now: datetime) -> None:
        order.append("recovery")
        recover(now)

    def observed_poll(state: dict) -> PollResult:
        order.append("poll")
        return poll(state)

    monkeypatch.setattr(run.backend, "write", observed_write)
    monkeypatch.setattr(run.engine.sessions, "recover", observed_recover)
    monkeypatch.setattr(run.adapter, "poll", observed_poll)
    run.provider.before_chat = lambda: order.append("provider")
    run.engine.run(NOW)
    assert order == ["retry", "recovery", "poll", "provider"]


@pytest.mark.parametrize("unconfirmed", [False, True])
def test_failed_or_unconfirmed_push_is_durable_and_retried_next_heartbeat(runtime: RuntimeFactory, unconfirmed: bool) -> None:
    backend = FakeMemory(failures=0 if unconfirmed else 1, unconfirmed=1 if unconfirmed else 0)
    run = runtime(events=(event(),), backend=backend)
    run.engine.run(NOW)
    assert run.memory.dirty == ["public/raw/2026-12-04.json"]
    reloaded = CachedMemory(backend, run.data_dir)
    assert reloaded.dirty == run.memory.dirty
    run.engine.run(NOW + timedelta(minutes=10))
    assert not run.memory.dirty
    assert not run.memory.contents
    assert json.loads(run.memory.path.read_text(encoding="utf-8")) == {"contents": {}, "dirty": []}
    records = json.loads(backend.contents["public/raw/2026-12-04.json"])
    assert len(records) == 1
    assert records[0]["direction"] == "in"


def test_confirmed_outbound_recovers_without_resending(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    call = ChatResult(tool_calls=(ToolCall("c", "x_reply", {"target_id": "e1", "text": "example"}),))
    run = runtime(events=(event(),), script=[call])
    append = run.ledger.append

    def fail_outbound(bucket: str, record: dict) -> None:
        if record["direction"] == "out":
            raise OSError("Simulated crash after confirmation")
        append(bucket, record)

    monkeypatch.setattr(run.ledger, "append", fail_outbound)
    with pytest.raises(OSError):
        run.engine.run(NOW)
    assert len(run.adapter.executed) == 1
    assert next(iter(StateStore(run.data_dir).data["attempts"].values()))["status"] == "confirmed"
    restored = runtime(data_dir=run.data_dir, script=[call, ChatResult()])
    restored.engine.run(NOW + timedelta(minutes=10))
    assert not restored.adapter.executed
    assert not restored.store.data["attempts"]
    assert not restored.store.data["pending"]
    records = [json.loads(line) for line in next(restored.ledger.root.rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()]
    assert [record["direction"] for record in records] == ["in", "out"]


def test_unknown_outbound_is_retained_blocks_scope_and_is_not_retried(runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    adapter = FakeAdapter(polls=[PollResult((event(),))], results=[OSError("fictional-secret-marker")])
    run = runtime(adapter=adapter, script=[ChatResult(tool_calls=(ToolCall("c", "x_reply", {"target_id": "e1", "text": "example"}),))])
    run.engine.run(NOW)
    restored = runtime(data_dir=run.data_dir)
    restored.engine.run(NOW + timedelta(minutes=10))
    assert not restored.adapter.executed
    assert not restored.provider.calls
    assert next(iter(restored.store.data["attempts"].values()))["status"] == "pending_reconciliation"
    assert restored.store.data["pending"]
    assert "fictional-secret-marker" not in caplog.text
    assert "action=outbound_pending_reconciliation" in caplog.text


def test_autonomous_post_recovers_without_repeating_and_next_completed_round_is_new(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    call = ChatResult(tool_calls=(ToolCall("c", "x_post", {"text": "autonomous example"}),))
    run = runtime(script=[call])
    append = run.ledger.append

    def crash_after_append(bucket: str, record: dict) -> None:
        append(bucket, record)
        raise OSError("Simulated crash after ledger append")

    monkeypatch.setattr(run.ledger, "append", crash_after_append)
    with pytest.raises(OSError):
        run.engine.run(NOW)
    restored = runtime(data_dir=run.data_dir, script=[call, ChatResult(), call, ChatResult()])
    restored.engine.run(NOW + timedelta(minutes=10))
    assert not restored.adapter.executed
    assert not restored.store.data["session_rounds"]
    restored.engine.run(NOW + timedelta(minutes=20))
    assert len(restored.adapter.executed) == 1
    records = next(restored.ledger.root.rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()
    assert len(records) == 2


def test_ledger_preserves_existing_lines_and_uses_local_day(runtime: RuntimeFactory) -> None:
    run = runtime()
    first = {"id": "a", "direction": "in", "platform": "x", "ts": "2026-12-03T18:00:00+00:00", "payload": {"text": "one"}}
    second = {**first, "id": "b", "payload": {"text": "two"}}
    run.ledger.append("public", first)
    path = run.ledger.root / "public/2026-12-04.jsonl"
    old = path.read_bytes()
    run.ledger.append("public", second)
    assert path.read_bytes().startswith(old)
    run.ledger.append("public", second)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2
    assert not run.backend.writes
    run.engine.synchronize(NOW)
    assert len(run.backend.writes) == 1
    assert len(json.loads(run.backend.contents["public/raw/2026-12-04.json"])) == 2


def test_local_memory_round_trip_list_search_and_escape(tmp_path: Path) -> None:
    memory = LocalMemory(tmp_path / "memory")
    assert memory.read("public/missing.md") is None
    assert memory.write("public/a.md", "Example content")
    assert memory.read("public/a.md") == "Example content"
    assert memory.list("public/") == ["public/a.md"]
    assert [hit.path for hit in memory.search("example", ["public/"])] == ["public/a.md"]
    with pytest.raises(ValueError):
        memory.read("public/../private/a.md")


def test_local_memory_rejects_symlink_escape(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Creating symlinks can require elevated Windows permissions")
    root = tmp_path / "memory"
    (root / "public").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "public/link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PermissionError):
        LocalMemory(root).write("public/link/a.md", "example")


def test_cache_filters_backend_results_outside_prefix_and_prefers_local_dirty(tmp_path: Path) -> None:
    class LeakyMemory(FakeMemory):
        def list(self, prefix: str) -> list[str]:
            return ["private/a.md", "public/a.md", "public/../private/b.md"]

        def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]:
            return [MemoryHit("private/a.md", "private marker"), MemoryHit("public/a.md", "old")]

    backend = LeakyMemory(unconfirmed=1)
    memory = CachedMemory(backend, tmp_path)
    memory.write("public/a.md", "new example")
    assert memory.list("public/") == ["public/a.md"]
    assert [hit.text for hit in memory.search("new", ["public/"])] == ["new example"]


def test_confirmed_cache_content_is_evicted_and_reads_use_backend(tmp_path: Path) -> None:
    backend = FakeMemory()
    memory = CachedMemory(backend, tmp_path)
    for index in range(20):
        assert memory.write(f"public/item-{index}.md", "confirmed example")
    assert len(memory.contents) == 20 and not backend.writes
    memory.flush()
    assert memory.contents == {}
    assert memory.dirty == []
    assert json.loads(memory.path.read_text(encoding="utf-8")) == {"contents": {}, "dirty": []}
    backend.contents["public/item-0.md"] = "remote update"
    assert memory.read("public/item-0.md") == "remote update"
    assert backend.reads[-1] == "public/item-0.md"
    restored = CachedMemory(backend, tmp_path)
    assert restored.read("public/item-0.md") == "remote update"
    assert len(restored.list("public/")) == 20
    assert [hit.text for hit in restored.search("remote", ["public/"])] == ["remote update"]


def test_dirty_cache_reads_survive_restart_and_are_evicted_after_retry(tmp_path: Path) -> None:
    backend = FakeMemory({"public/a.md": "remote old"}, failures=1)
    memory = CachedMemory(backend, tmp_path)
    assert memory.write("public/a.md", "pending new")
    restored = CachedMemory(backend, tmp_path)
    assert restored.read("public/a.md") == "pending new"
    assert not backend.reads
    assert [hit.text for hit in restored.search("pending", ["public/"])] == ["pending new"]
    assert not restored.search("old", ["public/"])
    restored.flush()
    assert restored.dirty == ["public/a.md"]
    restored.retry_dirty()
    assert not restored.contents and not restored.dirty
    assert restored.read("public/a.md") == "pending new"
    assert backend.reads == ["public/a.md"] * 4


@pytest.mark.parametrize("dry_run", [False, True])
def test_legacy_cache_retains_only_dirty_content(tmp_path: Path, dry_run: bool) -> None:
    path = tmp_path / "memory-cache.json"
    write_json(path, {"contents": {"public/clean.md": "stale", "public/pending.md": "pending"},
                      "dirty": ["public/pending.md"]})
    previous = path.read_bytes()
    memory = CachedMemory(FakeMemory({"public/clean.md": "fresh"}), tmp_path, dry_run=dry_run)
    assert memory.contents == {"public/pending.md": "pending"}
    assert memory.read("public/clean.md") == "fresh"
    assert memory.read("public/pending.md") == "pending"
    if dry_run:
        assert path.read_bytes() == previous
    else:
        assert json.loads(path.read_text(encoding="utf-8"))["contents"] == memory.contents


def test_seen_expires_and_duplicate_is_rearchived_after_restart(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    selected = replace(config, heartbeat=replace(config.heartbeat, seen_retention_days=2))
    item = event(kind="dm", group=True)
    run = runtime(settings=selected, events=(item,))
    run.engine.run(NOW)
    key = event_key(event_data(item))
    assert StateStore(run.data_dir).data["seen"] == {key: NOW.isoformat()}
    restored = runtime(settings=selected, data_dir=run.data_dir,
                       adapter=FakeAdapter(polls=[PollResult((item,)), PollResult((item,))]))
    restored.engine.run(NOW + timedelta(days=1))
    assert restored.store.data["seen"][key] == NOW.isoformat()
    restored.engine.run(NOW + timedelta(days=2))
    assert restored.store.data["seen"] == {key: (NOW + timedelta(days=2)).isoformat()}
    records = next(restored.ledger.root.rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()
    assert len(records) == 2
    assert json.loads(records[0])["id"] != json.loads(records[1])["id"]
    assert not restored.store.data["pending"]


def test_seen_prunes_old_entries_without_poll_results_and_keeps_pending_once(runtime: RuntimeFactory) -> None:
    item = event()
    run = runtime(provider=FakeProvider(estimate=10), events=(item,))
    key = event_key(event_data(item))
    run.store.data["seen"] = {"expired": (NOW - timedelta(days=15)).isoformat(),
                              "recent": (NOW - timedelta(days=13)).isoformat(),
                              key: (NOW - timedelta(days=14)).isoformat()}
    run.store.data["pending"] = [event_data(item)]
    run.engine.run(NOW)
    assert set(run.store.data["seen"]) == {"recent", key}
    assert run.store.data["seen"][key] == NOW.isoformat()
    assert run.store.data["pending"] == [event_data(item)]
    run.engine.run(NOW + timedelta(days=15))
    assert not run.store.data["seen"]
    assert run.store.data["pending"] == [event_data(item)]


def test_legacy_seen_list_is_migrated_then_expires(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.store.data["seen"] = ["legacy-key"]
    run.store.save()
    restored = runtime(data_dir=run.data_dir)
    restored.engine.run(NOW)
    assert StateStore(run.data_dir).data["seen"] == {"legacy-key": NOW.isoformat()}
    restored.engine.run(NOW + timedelta(days=14))
    assert not StateStore(run.data_dir).data["seen"]


def test_state_replacement_is_atomic_and_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = StateStore(tmp_path)
    store.save()
    previous = store.path.read_bytes()

    def fail_replace(source: str | Path, destination: str | Path) -> None:
        raise OSError("Simulated replacement failure")

    monkeypatch.setattr(os, "replace", fail_replace)
    store.data["pending"] = [{"example": "new"}]
    with pytest.raises(OSError):
        store.save()
    assert store.path.read_bytes() == previous
    assert not list(tmp_path.glob(".state.json.*"))
    if os.name != "nt":
        assert store.path.stat().st_mode & 0o777 == 0o600


def test_corrupt_state_is_rejected(tmp_path: Path) -> None:
    atomic_write(tmp_path / "state.json", "{ invalid")
    with pytest.raises(ValueError, match="Invalid state file"):
        StateStore(tmp_path)


def lock_child(directory: str, connection: Connection) -> None:
    try:
        with DataLock(Path(directory)):
            connection.send("acquired")
    except RuntimeError:
        connection.send("locked")
    finally:
        connection.close()


def test_second_process_cannot_acquire_data_lock(tmp_path: Path) -> None:
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    with DataLock(tmp_path):
        process = context.Process(target=lock_child, args=(str(tmp_path), child))
        process.start()
        child.close()
        try:
            assert parent.poll(10), "Lock probe did not finish"
            assert parent.recv() == "locked"
        finally:
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)
            parent.close()
        assert process.exitcode == 0
    with DataLock(tmp_path):
        pass

