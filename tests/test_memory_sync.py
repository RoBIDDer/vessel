"""Sleep-time memory synchronization and deferred runtime writes, entirely offline."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes import FakeMemory
from tests.fakes.openviking import OpenVikingTransport
from tests.test_session_capture import capture
from tests.test_instance_store import ROOT_URI, SETTINGS, source
from tests.test_schedule import plan
from tests.test_sessions import reply
from vessel import __version__
from vessel.__main__ import run_loop
from vessel.core.schedule import Wake
from vessel.instance_store import StateMirror
from vessel.memory.cache import CachedMemory
from vessel.memory.local import LocalMemory
from vessel.memory.openviking import OpenVikingMemory
from vessel.types import ChatResult


@pytest.mark.parametrize("sticks", [True, False])
def test_runtime_write_defers_processing_and_still_confirms_exact_text(sticks: bool) -> None:
    transport = OpenVikingTransport()
    transport.writes_stick = sticks
    remote = source(transport)
    for value in ({"version": 1, "example": "first"}, {"version": 1, "example": "second"}):
        assert remote.write_runtime(value) is sticks
    writes = [json.loads(call[3]) for call in transport.calls if call[0] == "POST"]
    assert len(writes) == 2 and all(body["defer_processing"] is True for body in writes)
    assert all("processing_mode" not in body for body in writes)
    assert all(body["content"].endswith("\n") for body in writes)
    assert [call[0] for call in transport.calls] == ["POST", "GET", "POST", "GET"]
    transport.writes_stick = True
    assert OpenVikingMemory(SETTINGS, "fictional-key", transport).write("public/note.md", "note\n")
    assert "defer_processing" not in json.loads(transport.calls[-2][3])
    assert json.loads(transport.calls[-2][3])["processing_mode"] == "vectors_only"
    assert transport.files[ROOT_URI + "public/note.md"] == "note\n"


def test_two_tool_writes_are_saved_and_visible_before_one_final_push(runtime: RuntimeFactory) -> None:
    run = runtime(script=[reply("memory_write", path="public/note.md", text="first"),
                          reply("memory_write", path="public/note.md", text="new marker"),
                          reply("memory_read", path="public/note.md"),
                          reply("memory_list", prefix="public/"),
                          reply("memory_search", query="marker"), ChatResult()])

    def before_chat() -> None:
        assert not run.backend.writes
        if run.memory.dirty:
            disk = json.loads(run.memory.path.read_text(encoding="utf-8"))
            assert disk["contents"] == run.memory.contents and disk["dirty"] == ["public/note.md"]

    run.provider.before_chat = before_chat
    run.engine.run(NOW)
    results = [json.loads(message["content"]) for message in run.provider.calls[-1][0] if message["role"] == "tool"]
    assert all(result["error"] is False for result in results)
    assert [result["data"] for result in results] == [
        {"saved": True}, {"saved": True}, "new marker", ["public/note.md"],
        [{"path": "public/note.md", "text": "new marker"}]]
    assert run.backend.writes == [("public/note.md", "new marker")]
    assert not run.memory.dirty and not run.memory.contents


@pytest.mark.parametrize("raises", [False, True])
def test_flush_keeps_only_failed_file_and_retries_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               caplog: pytest.LogCaptureFixture, raises: bool) -> None:
    caplog.set_level(logging.INFO)
    backend = FakeMemory()
    memory = CachedMemory(backend, tmp_path)
    write = backend.write

    def fail_one(path: str, text: str) -> bool:
        if path == "public/bad.md":
            if raises:
                raise OSError("fictional-failure")
            return False
        return write(path, text)

    monkeypatch.setattr(backend, "write", fail_one)
    memory.write("public/bad.md", "retry marker")
    memory.write("public/good.md", "saved marker")
    memory.flush()
    assert memory.dirty == ["public/bad.md"] and memory.contents == {"public/bad.md": "retry marker"}
    assert backend.contents == {"public/good.md": "saved marker"}
    assert "action=memory_flushed confirmed=1 remaining=1" in caplog.text
    monkeypatch.setattr(backend, "write", write)
    restored = CachedMemory(backend, tmp_path)
    restored.retry_dirty()
    assert not restored.contents and not restored.dirty
    assert backend.contents["public/bad.md"] == "retry marker"
    assert "action=memory_flushed confirmed=1 remaining=0" in caplog.text
    caplog.clear()
    restored.flush()
    assert "action=memory_flushed" not in caplog.text


def test_flush_compares_before_writing_and_requires_exact_readback(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeMemory({"public/same.md": "same\n"})
    memory = CachedMemory(backend, tmp_path)
    memory.write("public/same.md", "same\n")
    memory.flush()
    assert not backend.writes and not memory.dirty
    monkeypatch.setattr(backend, "write", lambda path, text: True)
    memory.write("public/new.md", "new\n")
    memory.flush()
    assert memory.dirty == ["public/new.md"]
    backend.contents["public/new.md"] = "new"
    memory.flush()
    assert memory.dirty == ["public/new.md"]
    backend.contents["public/new.md"] = "new\n"
    memory.flush()
    assert not memory.dirty


def test_local_cache_save_failure_raises_without_backend_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeMemory()
    memory = CachedMemory(backend, tmp_path)

    def fail() -> None:
        raise OSError("fictional-cache-failure")

    monkeypatch.setattr(memory, "_save", fail)
    with pytest.raises(OSError):
        memory.write("public/note.md", "pending")
    assert not backend.writes and not memory.path.exists()


@pytest.mark.parametrize("failure", [None, "capture", "flush", "mirror"])
def test_sync_order_and_independent_failures(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch,
                                           failure: str | None) -> None:
    run = runtime()
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.mirror = StateMirror(source(transport), run.store, run.config)
    order: list[str] = []

    def record(name: str) -> None:
        order.append(name)
        if name == failure:
            raise OSError("fictional-hook-failure")

    monkeypatch.setattr(run.engine.capture, "sync", lambda *args: record("capture"))
    monkeypatch.setattr(run.memory, "flush", lambda: record("flush"))
    monkeypatch.setattr(run.engine.mirror, "sync", lambda *args: record("mirror"))
    run.engine.synchronize(NOW)
    assert order == ["capture", "flush", "mirror"]


def test_failed_memory_push_does_not_block_real_capture_or_mirror(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event(),), backend=FakeMemory(failures=1))
    transport = OpenVikingTransport()
    run.engine.capture = capture(transport, run.store)
    run.engine.mirror = StateMirror(source(transport), run.store, run.config)
    result = run.engine.run(NOW)
    assert result.main_completed and run.memory.dirty == ["public/raw/2026-12-04.json"]
    assert len(transport.sessions) == 2 and all(session["messages"] for session in transport.sessions.values())
    assert ROOT_URI + "runtime/state.json" in transport.files
    paths = [urlsplit(call[1]).path for call in transport.calls]
    assert paths.index("/api/v1/content/write") > max(index for index, path in enumerate(paths) if path.endswith("messages/batch"))


@pytest.mark.parametrize("ending", ["normal", "planned", "error", "stop"])
def test_all_wake_endings_flush(runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch, ending: str) -> None:
    run = runtime()
    wake = Wake(NOW, "planned", plan(run)) if ending == "planned" else None
    # Queue during recovery, after the opening retry, to exercise the final hook.
    monkeypatch.setattr(run.engine.sessions, "recover", lambda now: run.memory.write("public/end.md", "pending"))
    if ending == "stop":
        run.memory.write("public/end.md", "pending")
        run.engine.stop(NOW)
    elif ending == "error":
        def fail(*args: object) -> bool:
            raise OSError("fictional-poll-failure")
        monkeypatch.setattr(run.engine, "_poll", fail)
        with pytest.raises(OSError):
            run.engine.run(NOW)
    else:
        run.engine.run(NOW, wake)
    assert run.backend.writes == [("public/end.md", "pending")]
    assert not run.memory.dirty


def test_startup_flushes_old_dirty_before_first_wait(runtime: RuntimeFactory) -> None:
    run = runtime()
    plan(run, minutes=1440)
    run.store.data["schedule_pending"] = False
    run.store.save()
    run.memory.write("public/old.md", "old pending")
    run = runtime(data_dir=run.data_dir)
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        assert run.backend.contents == {"public/old.md": "old pending"}
        assert not run.memory.dirty and not run.provider.calls and not run.adapter.polled
        sleeps.append(seconds)

    assert run_loop(run.engine, clock=lambda: NOW, sleep=sleep, should_stop=lambda: bool(sleeps)) == 0
    assert sleeps == [60] and run.backend.writes == [("public/old.md", "old pending")]


def test_dry_run_neither_saves_nor_flushes_existing_dirty(runtime: RuntimeFactory) -> None:
    original = runtime()
    original.memory.write("public/old.md", "pending")
    before = original.memory.path.read_bytes()
    run = runtime(data_dir=original.data_dir, dry_run=True,
                  script=[reply("memory_write", path="public/new.md", text="new"), ChatResult()])
    run.engine.synchronize(NOW)
    run.memory.flush()
    run.engine.run(NOW)
    run.engine.stop(NOW)
    assert run.memory.path.read_bytes() == before
    assert run.memory.contents == {"public/old.md": "pending"} and not run.backend.writes
    result = next(message for message in run.provider.calls[-1][0] if message["role"] == "tool")
    assert json.loads(result["content"])["data"] == {"saved": False}


def test_local_mode_defers_target_directory_until_wake_end(runtime: RuntimeFactory, tmp_path: Path) -> None:
    run = runtime(script=[reply("memory_write", path="public/note.md", text="local note"), ChatResult()])
    root = tmp_path / "local-memory"
    run.memory.backend = LocalMemory(root)

    def before_chat() -> None:
        assert not root.exists()

    run.provider.before_chat = before_chat
    run.engine.run(NOW)
    assert (root / "public/note.md").read_text(encoding="utf-8") == "local note"
    assert not run.memory.dirty


def test_maintainer_and_version_headings_demote_but_seen_titles_stay_original(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.store.data.update(seen_version="0.4.0", tool_baseline=run.engine.lifecycle.baseline)
    title = "## 2026-12-05 X"
    run.engine.documents = {"updates": title + "\nKeep ## inline and ### Details.\n### Details\nReason."}
    run.engine.run(NOW)
    prompt = run.provider.calls[0][0][1]["content"]
    assert "### Maintainer notes\n#### 2026-12-05 X" in prompt
    assert "Keep ## inline and ### Details.\n### Details\nReason." in prompt
    assert f"### Software updates (0.4.0 → {__version__})\n" in prompt
    assert "#### 0.4.1\n" in prompt and "\n## 0.4.1\n" not in prompt
    assert run.store.data["updates_seen"] == [title]
    run.engine.run(NOW + timedelta(minutes=10))
    assert "## Back online" not in run.provider.calls[-1][0][1]["content"]
