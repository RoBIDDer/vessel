"""Offline and update notices stay pending until the main session completes."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import logging
from pathlib import Path

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes import FakeAdapter
from tests.test_sessions import reply
from vessel import __version__
from vessel.core.lifecycle import Lifecycle, record_start, software_updates
from vessel.core.state import StateStore, atomic_write, initial_state, write_json
from vessel.types import ChatResult, Scope


@pytest.mark.parametrize("kind", ["normal", "abnormal", "brief", "sleeping"])
def test_offline_detection(runtime: RuntimeFactory, kind: str) -> None:
    run = runtime()
    run.store.data["last_alive"] = NOW.isoformat()
    if kind == "normal":
        run.store.data["stopped_at"] = (NOW + timedelta(minutes=1)).isoformat()
    if kind == "sleeping":
        run.store.data["schedule"] = {"at": (NOW + timedelta(hours=2)).isoformat()}
    now = NOW + timedelta(minutes=14 if kind == "brief" else 20)
    record_start(run.store, now, 10)
    intervals = run.store.data["offline"]
    assert len(intervals) == (1 if kind in {"normal", "abnormal"} else 0)
    if intervals:
        assert intervals[0]["certain"] == (kind == "normal")
        assert intervals[0]["to"] == now.isoformat()
    assert run.store.data["stopped_at"] is None


def test_offline_keeps_five_intervals_and_formats_uncertainty(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.store.data["seen_version"] = __version__
    run.store.data["tool_baseline"] = run.engine.lifecycle.baseline
    for index in range(7):
        run.store.data["stopped_at"] = (NOW + timedelta(hours=index)).isoformat()
        record_start(run.store, NOW + timedelta(hours=index, minutes=5), 10)
    assert len(run.store.data["offline"]) == 5
    run.store.data["offline"][0]["certain"] = False
    text = run.engine.lifecycle.notice({})
    assert "last activity at 2026-12-04 16:00, exact time unknown" in text
    assert "Offline from 2026-12-04 17:00" in text and "0 h 5 min" in text
    assert "No reason was recorded." in text


def test_tool_add_remove_price_and_dm_union(runtime: RuntimeFactory) -> None:
    run = runtime(adapter=FakeAdapter(write_price=0.25))
    state = run.store.data
    state.update(seen_version=__version__, tool_baseline={"main": {"removed": 0, "x_post": 0.1}, "dm": {}})
    text = run.engine.lifecycle.notice({})
    assert "New (main): next_wake" in text and "Decide how many minutes to sleep" in text
    assert "Removed (main): removed" in text and "x_post: 0.1 → 0.25 USD" in text
    assert "New (dm): x_dm_reply" in text
    assert "next_wake" not in run.engine.lifecycle.baseline["dm"]


def test_tool_price_becoming_known_is_not_announced_as_a_change(runtime: RuntimeFactory) -> None:
    run = runtime(adapter=FakeAdapter(write_price=0.25))
    run.store.data.update(seen_version=__version__, tool_baseline={"main": {"x_post": None}, "dm": {}})
    assert "Price changed" not in run.engine.lifecycle.notice({})


def test_software_version_range_is_numeric_order() -> None:
    text = "## 0.10.0\nten\n## 0.4.0\nfour\n## 0.3.0\nthree\n## 0.2.0\ntwo\n"
    assert software_updates(text, "0.2.0", "0.10.0") == ["## 0.3.0\nthree", "## 0.4.0\nfour", "## 0.10.0\nten"]
    assert software_updates(text, "0.3.0", "0.4.0") == ["## 0.4.0\nfour"]


def test_missing_software_updates_logs_and_skips(runtime: RuntimeFactory, tmp_path: Path,
                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    run = runtime()
    run.engine.lifecycle = Lifecycle(run.config, run.store, run.engine.sessions, tmp_path / "missing.md")
    assert run.engine.lifecycle.notice({}) == ""
    assert "action=software_updates_unavailable" in caplog.text


@pytest.mark.parametrize("legacy", [False, True])
def test_first_start_and_legacy_only_establish_baselines(runtime: RuntimeFactory, legacy: bool) -> None:
    run = runtime()
    if legacy:
        old = initial_state()
        for name in ("seen_version", "tool_baseline", "updates_seen", "offline", "schedule"):
            del old[name]
        write_json(run.store.path, old)
        run.store.data = StateStore(run.data_dir).data
    run.engine.documents = {"updates": "## 2026-12-01 Existing\nOriginal maintainer entry"}
    run.engine.run(NOW)
    assert "## Back online" not in run.provider.calls[0][0][1]["content"]
    assert run.store.data["seen_version"] == __version__
    assert run.store.data["updates_seen"] == ["## 2026-12-01 Existing"]


@pytest.mark.parametrize("completed", [False, True])
def test_notice_visibility_and_acknowledgment(runtime: RuntimeFactory, completed: bool) -> None:
    run = runtime(events=(event("owner", kind="dm", author="1000001", conversation="owner"),
                          event("other", kind="dm", conversation="other")),
                  script=[ChatResult() if completed else RuntimeError("example"), ChatResult(), ChatResult()])
    state = run.store.data
    state.update(seen_version="0.3.0", tool_baseline=run.engine.lifecycle.baseline,
                 updates_seen=["## 2026-12-01 Old"],
                 offline=[{"from": (NOW - timedelta(hours=1)).isoformat(), "to": NOW.isoformat(), "certain": True}])
    run.engine.documents = {"updates": "## 2026-12-01 Old\nseen body\n## 2026-12-04 New\nmaintainer-body-marker"}
    run.engine.run(NOW)
    texts = [messages[1]["content"] for messages, _, _ in run.provider.calls]
    assert texts[0].index("## Now") < texts[0].index("## Wake") < texts[0].index("## Back online")
    assert "maintainer-body-marker" in texts[0] and "seen body" not in texts[0]
    assert f"### Software updates (0.3.0 → {__version__})" in texts[0]
    if completed:
        assert "## Back online" in texts[1] and "## Wake" not in texts[1]
        assert "## Back online" not in texts[2]
    assert bool(state["offline"]) != completed
    assert ("## 2026-12-04 New" in state["updates_seen"]) == completed
    run.engine.run(NOW + timedelta(minutes=10))
    following_main = next(messages[1]["content"] for messages, _, _ in run.provider.calls[len(texts):]
                          if "Session: main\n" in messages[1]["content"])
    assert ("## Back online" in following_main) != completed


def test_main_before_other_dm_still_delivers_snapshot_to_owner_only(runtime: RuntimeFactory) -> None:
    run = runtime(events=(event("mention", author="1000001"), event("dm", kind="dm")))
    run.store.data.update(seen_version="0.3.0", tool_baseline=run.engine.lifecycle.baseline)
    run.engine.run(NOW)
    assert "## Back online" in run.provider.calls[0][0][1]["content"]
    assert "## Back online" not in run.provider.calls[1][0][1]["content"]


def test_signal_handler_finishes_wake_then_syncs_and_restores_handlers(runtime: RuntimeFactory,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    run = runtime()
    handlers: dict[int, object] = {}
    restored: list[int] = []

    def install(signum: int, handler: object) -> object:
        if callable(handler):
            handlers[signum] = handler
            return "previous"
        restored.append(signum)
        return None

    monkeypatch.setattr(entry.signal, "signal", install)
    monkeypatch.setattr(entry, "load_config", lambda path: replace(run.config, data_dir=str(run.data_dir)))
    monkeypatch.setattr(entry, "build_provider", lambda config: run.provider)
    monkeypatch.setattr(entry, "utcnow", lambda: NOW)
    monkeypatch.setattr(entry, "Heartbeat", lambda *args, **kwargs: run.engine)
    run.provider.before_chat = lambda: handlers[entry.signal.SIGTERM](entry.signal.SIGTERM, None)
    synced: list[str | None] = []
    monkeypatch.setattr(run.engine, "synchronize", lambda now, limits=None: synced.append(run.store.data["stopped_at"]))
    assert entry.main(["run", "--instance", str(ROOT / "instances/example")]) == 0
    assert len(run.provider.calls) == 1 and run.store.data["stopped_at"] == NOW.isoformat()
    assert synced == [None, None, NOW.isoformat()] and len(restored) == 2


def test_version_matches_project_metadata() -> None:
    import tomllib

    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert metadata["project"]["version"] == __version__ == "0.12.1"
