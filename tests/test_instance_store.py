"""Instance loading/import and mirror ownership, entirely over fake HTTP."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

import vessel.__main__ as entry
from tests.conftest import NOW, RuntimeFactory
from tests.fakes.openviking import OpenVikingTransport
from tests.test_config import sample, save
from vessel.config import ConfigError, InstanceConfig, load_config
from vessel.core.state import StateStore, atomic_write, initial_state
from vessel.instance_store import ENVIRONMENT, LocalInstance, OpenVikingInstance, StateMirror, TakenOver
from vessel.memory.openviking import OpenVikingClient, OpenVikingMemory
from vessel.types import MemoryUnavailable, Scope
from vessel.core.session import Limits
from tests.test_sessions import reply
from vessel.types import ChatResult

ROOT_URI = "viking://user/example/memories/example/"
SETTINGS = {"url": "https://ov.example.invalid", "root_uri": ROOT_URI}


def source(transport: OpenVikingTransport) -> OpenVikingInstance:
    return OpenVikingInstance(OpenVikingClient(SETTINGS, "fictional-ov-key", transport))


def instance_text() -> str:
    data = sample()
    data["memory"] = {"timeout_seconds": 9}
    return yaml.safe_dump(data)


@pytest.mark.parametrize("field", ["url", "root_uri", "api_key_env", "extra", "kind"])
def test_remote_memory_forbids_connection_fields_and_other_backends(field: str) -> None:
    data = sample()
    data["memory"] = {field: "local" if field == "kind" else "fictional"}
    with pytest.raises(ConfigError) as error:
        load_config(text=yaml.safe_dump(data), ov_mode=True)
    if field in {"url", "root_uri", "api_key_env"}:
        assert "environment variables" in str(error.value)


@pytest.mark.parametrize("missing", [*ENVIRONMENT, "--data"])
@pytest.mark.parametrize("command", [["run", "--once"], ["check"], ["x-auth", "status"]])
def test_remote_cli_missing_names_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str], missing: str, command: list[str]) -> None:
    for name, value in zip(ENVIRONMENT, (SETTINGS["url"], "fictional-secret-marker", ROOT_URI)):
        monkeypatch.setenv(name, value)
    if missing != "--data":
        monkeypatch.delenv(missing)
    args = command + ([] if missing == "--data" else ["--data", str(tmp_path / "data")])
    assert entry.main(args) == 2
    output = capsys.readouterr().out
    assert missing in output
    assert all(value not in output for value in (SETTINGS["url"], "fictional-secret-marker", ROOT_URI))
    assert not list(tmp_path.iterdir())


def test_remote_configuration_loaded_once_and_documents_reloaded() -> None:
    transport = OpenVikingTransport({ROOT_URI + "instance/instance.yaml": instance_text(),
                                   ROOT_URI + "instance/soul.md": "first soul"})
    remote = source(transport)
    config = remote.configuration()
    assert config.memory["root_uri"] == ROOT_URI and config.memory["api_key_env"] == "VESSEL_OV_API_KEY"
    assert remote.client.timeout == 9
    assert remote.documents()["soul"] == "first soul"
    transport.files[ROOT_URI + "instance/soul.md"] = "second soul"
    assert remote.documents()["soul"] == "second soul"
    reads = [parse_qs(urlsplit(call[1]).query).get("uri", [None])[0] for call in transport.calls]
    assert reads.count(ROOT_URI + "instance/instance.yaml") == 1
    assert reads.count(ROOT_URI + "instance/soul.md") == 2


def test_configuration_failure_retries_each_minute_without_real_sleep(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport({ROOT_URI + "instance/instance.yaml": instance_text()})
    transport.failures[("GET", "content/read")] = 2
    sleeps: list[float] = []
    config = entry.load_remote_configuration(source(transport), sleep=sleeps.append, should_stop=lambda: False)
    assert config is not None and config.name == "example" and sleeps == [60, 60]
    assert caplog.text.count("action=instance_unavailable") == 2


def test_bad_configuration_exits_without_retry() -> None:
    remote = source(OpenVikingTransport({ROOT_URI + "instance/instance.yaml": "not: valid"}))
    sleeps: list[float] = []
    with pytest.raises(ConfigError):
        entry.load_remote_configuration(remote, sleep=sleeps.append, should_stop=lambda: False)
    assert sleeps == []


def test_documents_cache_is_process_only_and_missing_files_are_empty(tmp_path: Path) -> None:
    transport = OpenVikingTransport({ROOT_URI + "instance/soul.md": "soul"})
    remote = source(transport)
    assert remote.documents() == {"soul": "soul", "milestones": "", "persona": "", "conduct": "", "updates": ""}
    transport.unavailable.add(ROOT_URI + "instance/soul.md")
    assert remote.documents()["soul"] == "soul"
    with pytest.raises(MemoryUnavailable):
        source(transport).documents()
    assert not list(tmp_path.iterdir())


def test_unavailable_documents_skip_model_after_poll_and_recover(runtime: RuntimeFactory,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport()
    transport.unavailable.add(ROOT_URI + "instance/soul.md")
    run = runtime()
    run.engine.source = source(transport)
    run.engine.run(NOW)
    assert run.adapter.polled and not run.provider.calls and "action=instance_unavailable" in caplog.text
    transport.unavailable.clear()
    run.engine.run(NOW + timedelta(minutes=10))
    assert len(run.provider.calls) == 1


def test_local_documents_reload_each_wake(runtime: RuntimeFactory, tmp_path: Path) -> None:
    run = runtime()
    path = tmp_path / "instance"
    atomic_write(path / "soul.md", "first")
    run.engine.source = LocalInstance(path)
    run.engine.run(NOW)
    atomic_write(path / "soul.md", "second")
    run.engine.run(NOW + timedelta(minutes=10))
    assert "# Soul\nfirst" in run.provider.calls[0][0][0]["content"]
    assert "# Soul\nsecond" in run.provider.calls[1][0][0]["content"]


def test_import_preflights_all_files_and_force_confirms(tmp_path: Path) -> None:
    data = sample()
    data["memory"] = {"kind": "openviking"}
    save(tmp_path, data)
    atomic_write(tmp_path / "soul.md", "new soul")
    transport = OpenVikingTransport({ROOT_URI + "instance/soul.md": "old soul"})
    remote = source(transport)
    assert remote.import_instance(tmp_path) == ["soul.md"]
    assert not any(call[0] == "POST" for call in transport.calls)
    transport.calls.clear()
    assert remote.import_instance(tmp_path, force=True) == []
    assert [urlsplit(call[1]).path for call in transport.calls][-4:] == [
        "/api/v1/content/write", "/api/v1/content/read", "/api/v1/content/write", "/api/v1/content/read"]
    assert transport.files[ROOT_URI + "instance/soul.md"] == "new soul"
    assert all("defer_processing" not in json.loads(call[3]) for call in transport.calls if call[0] == "POST")


def test_import_refuses_unconfirmed_write(tmp_path: Path) -> None:
    data = sample()
    data["memory"] = {}
    save(tmp_path, data)
    transport = OpenVikingTransport()
    transport.writes_stick = False
    with pytest.raises(MemoryUnavailable):
        source(transport).import_instance(tmp_path)


@pytest.mark.parametrize("path", ["instance/soul.md", "runtime/state.json"])
@pytest.mark.parametrize("operation", ["read", "write"])
def test_memory_backend_refuses_instance_and_runtime(path: str, operation: str) -> None:
    transport = OpenVikingTransport()
    memory = OpenVikingMemory(SETTINGS, "fictional-ov-key", transport)
    with pytest.raises(ValueError):
        memory.read(path) if operation == "read" else memory.write(path, "forbidden")
    assert not transport.calls


@pytest.mark.parametrize("path", ["instance/soul.md", "runtime/state.json"])
@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("scope", [Scope("main"), Scope("dm", "x", "c1", "1000002"),
                                   Scope("dm", "x", "owner", "1000001", True)])
def test_model_tools_cannot_access_instance_or_runtime(runtime: RuntimeFactory, path: str,
                                                      operation: str, scope: Scope) -> None:
    args = {"path": path, **({"text": "forbidden"} if operation == "write" else {})}
    run = runtime(script=[reply("memory_" + operation, **args), ChatResult()])
    run.backend.contents[path] = "hidden-instance-marker"
    result = run.engine.sessions.run(scope, "", "", [], NOW, Limits(), [])
    assert json.loads(result.messages[-2]["content"])["error"]
    assert not run.backend.writes and not run.backend.reads
    assert "hidden-instance-marker" not in json.dumps(result.messages)


def mirrored_state(**overrides: object) -> dict:
    return {**initial_state(), "host": "foreign-host", "last_alive": NOW.isoformat(),
            "mirrored_at": NOW.isoformat(), **overrides}


@pytest.mark.parametrize("local_exists", [False, True])
def test_same_host_mirror_prefers_local_state_and_reuses_host(tmp_path: Path, config: InstanceConfig,
                                                           local_exists: bool) -> None:
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    if local_exists:
        store.data["seen"] = {"local": NOW.isoformat()}
        store.save()
    mirror = StateMirror(source(transport), store, config)
    remote_state = mirrored_state(host=mirror.host, seen={"remote": NOW.isoformat()})
    transport.files[ROOT_URI + "runtime/state.json"] = json.dumps(remote_state)
    mirror.start(NOW)
    assert store.data["seen"] == {"local" if local_exists else "remote": NOW.isoformat()}
    assert "host" not in store.data and "mirrored_at" not in store.data
    assert StateStore(tmp_path).data == store.data
    host = mirror.host
    store.data["seen"] = {"local": NOW.isoformat()}
    store.save()
    again = StateMirror(source(transport), store, config)
    again.start(NOW)
    assert again.host == host and "local" in store.data["seen"]
    assert (tmp_path / "host_id").read_text(encoding="utf-8").strip() == host


@pytest.mark.parametrize("admission", ["stopped", "expired", "takeover"])
@pytest.mark.parametrize("pending", [False, True])
def test_foreign_mirror_replaces_stale_local_state_and_is_written_back(tmp_path: Path, config: InstanceConfig,
                                                                     admission: str, pending: bool) -> None:
    store = StateStore(tmp_path)
    store.data.update(seen={"stale": NOW.isoformat()}, cursors={"x": "stale-cursor"},
                      completed_actions={"stale-action": {}}, stale_only=True)
    store.save()
    remote_state = mirrored_state(
        seen={"remote": NOW.isoformat()}, cursors={"x": "remote-cursor"},
        completed_actions={"remote-action": {}}, schedule_pending=pending,
        schedule={"at": (NOW + timedelta(hours=20)).isoformat()})
    if admission == "stopped":
        remote_state["stopped_at"] = (NOW - timedelta(seconds=1)).isoformat()
    elif admission == "expired":
        remote_state["schedule"]["at"] = (NOW - timedelta(minutes=11)).isoformat()
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": json.dumps(remote_state)})
    mirror = StateMirror(source(transport), store, config)
    mirror.start(NOW, takeover=admission == "takeover")
    expected = {key: value for key, value in remote_state.items() if key not in {"host", "mirrored_at"}}
    if pending:
        expected.update(schedule=None, schedule_pending=False)
    assert store.data == expected and StateStore(tmp_path).data == expected
    mirror.sync(NOW)
    saved = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
    assert saved == {**expected, "host": mirror.host, "mirrored_at": NOW.isoformat()}


@pytest.mark.parametrize("scheduled", [False, True])
def test_stopped_foreign_host_within_active_window_allows_start(tmp_path: Path, config: InstanceConfig,
                                                              scheduled: bool) -> None:
    remote_state = mirrored_state(stopped_at=(NOW - timedelta(seconds=1)).isoformat(),
                                 schedule={"at": (NOW + timedelta(hours=20)).isoformat()} if scheduled else None)
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": json.dumps(remote_state)})
    store = StateStore(tmp_path)
    mirror = StateMirror(source(transport), store, config)
    mirror.start(NOW)
    assert store.data["stopped_at"] == remote_state["stopped_at"]
    assert store.data["schedule"] == remote_state["schedule"]
    mirror.sync(NOW)
    assert json.loads(transport.files[ROOT_URI + "runtime/state.json"])["host"] == mirror.host


def test_missing_mirror_preserves_existing_local_state(tmp_path: Path, config: InstanceConfig) -> None:
    store = StateStore(tmp_path)
    store.data["seen"] = {"local": NOW.isoformat()}
    store.save()
    expected = deepcopy(store.data)
    mirror = StateMirror(source(OpenVikingTransport()), store, config)
    mirror.start(NOW)
    assert store.data == expected and StateStore(tmp_path).data == expected


@pytest.mark.parametrize("scheduled", [False, True])
def test_active_foreign_host_refused_takeover_claims_immediately(tmp_path: Path, config: InstanceConfig,
                                                               scheduled: bool) -> None:
    state = mirrored_state(schedule={"at": (NOW + timedelta(hours=20)).isoformat()} if scheduled else None)
    transport = OpenVikingTransport({ROOT_URI + "runtime/state.json": json.dumps(state)})
    store = StateStore(tmp_path)
    store.data["seen"] = {"local": NOW.isoformat()}
    store.save()
    expected = deepcopy(store.data)
    mirror = StateMirror(source(transport), store, config)
    with pytest.raises(RuntimeError, match="--takeover"):
        mirror.start(NOW)
    assert store.data == expected and StateStore(tmp_path).data == expected
    assert not any(call[0] == "POST" for call in transport.calls)
    mirror.start(NOW, takeover=True)
    saved = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
    assert saved["host"] == mirror.host and saved["last_alive"] == NOW.isoformat()
    assert saved["seen"] == store.data["seen"] == {}
    assert transport.calls[-1][0] == "GET"


def test_mirror_confirm_retry_change_detection_and_newer_host_stop(tmp_path: Path, config: InstanceConfig,
                                                                 caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    transport = OpenVikingTransport()
    store = StateStore(tmp_path)
    mirror = StateMirror(source(transport), store, config)
    mirror.start(NOW)
    transport.writes_stick = False
    mirror.sync(NOW)
    assert mirror.last_mirrored is None and "action=mirror_failed" in caplog.text
    transport.writes_stick = True
    mirror.sync(NOW)
    writes = sum(call[0] == "POST" for call in transport.calls)
    mirror.sync(NOW)
    assert sum(call[0] == "POST" for call in transport.calls) == writes
    state = json.loads(transport.files[ROOT_URI + "runtime/state.json"])
    state.update(host="other-host", mirrored_at=(NOW + timedelta(seconds=1)).isoformat())
    transport.files[ROOT_URI + "runtime/state.json"] = json.dumps(state)
    with pytest.raises(TakenOver):
        mirror.sync(NOW + timedelta(minutes=1))
    assert sum(call[0] == "POST" for call in transport.calls) == writes
    assert "action=taken_over" in caplog.text


def test_dry_run_does_not_write_host_or_mirror(tmp_path: Path, config: InstanceConfig) -> None:
    transport = OpenVikingTransport()
    mirror = StateMirror(source(transport), StateStore(tmp_path, dry_run=True), config)
    mirror.start(NOW, takeover=True)
    mirror.sync(NOW)
    assert not list(tmp_path.iterdir()) and all(call[0] == "GET" for call in transport.calls)


@pytest.mark.parametrize("command", ["run", "check", "x-auth"])
def test_remote_cli_wiring_uses_environment_and_fake_transport(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              command: str) -> None:
    from tests.fakes import FakeProvider

    transport = OpenVikingTransport({ROOT_URI + "instance/instance.yaml": instance_text()})
    for name, value in zip(ENVIRONMENT, (SETTINGS["url"], "fictional-ov-key", ROOT_URI)):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(entry, "OpenVikingClient", lambda settings, key: OpenVikingClient(settings, key, transport))
    monkeypatch.setattr(entry, "OpenVikingMemory", lambda settings, key: OpenVikingMemory(settings, key, transport))
    provider = FakeProvider()
    monkeypatch.setattr(entry, "build_provider", lambda settings: provider)
    monkeypatch.setattr(entry, "utcnow", lambda: NOW)
    data = tmp_path / "data"
    if command == "run":
        args = ["run", "--once", "--data", str(data)]
    elif command == "check":
        monkeypatch.setattr(entry, "check_instance", lambda config, directory, **kwargs: 0 if
                            config.memory["root_uri"] == ROOT_URI and directory == data else 1)
        args = ["check", "--data", str(data)]
    else:
        monkeypatch.setattr(entry, "x_auth_command", lambda config, directory, command, url: 0 if
                            config.memory["api_key_env"] == "VESSEL_OV_API_KEY" and directory == data else 1)
        args = ["x-auth", "status", "--data", str(data)]
    assert entry.main(args) == 0
    if command == "run":
        assert len(provider.calls) == 1 and transport.sessions
        assert ROOT_URI + "runtime/state.json" in transport.files
        assert not any("commit" in call[1] for call in transport.calls)
    else:
        assert not data.exists()


def test_import_cli_reports_conflicts_and_force(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                               capsys: pytest.CaptureFixture[str]) -> None:
    data = sample()
    data["memory"] = {}
    save(tmp_path, data)
    transport = OpenVikingTransport({ROOT_URI + "instance/instance.yaml": "existing"})
    for name, value in zip(ENVIRONMENT, (SETTINGS["url"], "fictional-ov-key", ROOT_URI)):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(entry, "OpenVikingClient", lambda settings, key: OpenVikingClient(settings, key, transport))
    assert entry.main(["instance", "import", str(tmp_path)]) == 1
    assert "Already exists: instance.yaml" in capsys.readouterr().out
    assert entry.main(["instance", "import", str(tmp_path), "--force"]) == 0
    assert transport.files[ROOT_URI + "instance/instance.yaml"] != "existing"
