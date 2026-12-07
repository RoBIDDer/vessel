"""Shared offline fixtures; every attempted network connection fails the test."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import os
import socket
from types import SimpleNamespace
from typing import Any, Callable

import pytest

os.environ["CHAT_XDK_API_BASE_URL"] = "http://chat-xdk.invalid"

from tests.fakes import FakeAdapter, FakeMemory, FakeProvider
from vessel.config import InstanceConfig, load_config
from vessel.core.heartbeat import Heartbeat
from vessel.core.state import StateStore
from vessel.ledger import Ledger
from vessel.memory.cache import CachedMemory
from vessel.interfaces import Guard
from vessel.types import ChatResult, InboundEvent, PollResult

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
RuntimeFactory = Callable[..., SimpleNamespace]


@pytest.fixture(scope="session", autouse=True)
def disable_chat_xdk_features() -> None:
    try:
        import chat_xdk
    except ImportError:
        return

    def unavailable(*args: Any, **kwargs: Any) -> None:
        raise OSError("Chat XDK features are disabled in offline tests")

    # SDK workers can outlive tests and teardown; never restore the network-backed function.
    chat_xdk._get_features = unavailable


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Tests must not access the network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)


@pytest.fixture
def config() -> InstanceConfig:
    return load_config(ROOT / "instances" / "example")


def event(event_id: str = "e1", *, kind: str = "mention", author: str = "1000002",
          conversation: str = "c1", text: str = "public example", at: datetime = NOW,
          platform: str = "x", group: bool = False) -> InboundEvent:
    return InboundEvent(platform, event_id, kind, conversation, author, text, at,
                        ref_id=event_id, is_group=group)


@pytest.fixture
def runtime(tmp_path: Path, config: InstanceConfig) -> RuntimeFactory:
    def build(*, events: tuple[InboundEvent, ...] = (), script: list[ChatResult | Exception] | None = None,
              settings: InstanceConfig | None = None, provider: FakeProvider | None = None,
              adapter: FakeAdapter | None = None, adapters: dict[str, FakeAdapter] | None = None,
              backend: FakeMemory | None = None, dry_run: bool = False,
              data_dir: Path | None = None, guards: list[Guard] | None = None) -> SimpleNamespace:
        selected = settings or config
        directory = data_dir or tmp_path / "runtime"
        store = StateStore(directory, dry_run=dry_run)
        model = provider if provider is not None else FakeProvider(script)
        platform = adapter if adapter is not None else FakeAdapter(polls=[PollResult(events)])
        platforms = adapters if adapters is not None else {"x": platform}
        remote = backend if backend is not None else FakeMemory()
        memory = CachedMemory(remote, directory, dry_run=dry_run)
        ledger = Ledger(directory, memory, selected.zone, dry_run=dry_run)
        engine = Heartbeat(selected, store, model, platforms, memory, ledger, guards)
        return SimpleNamespace(engine=engine, store=store, provider=model, adapter=platform,
                               backend=remote, memory=memory, ledger=ledger, config=selected, data_dir=directory)

    return build

