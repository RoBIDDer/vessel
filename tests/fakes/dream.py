"""Shared synthetic dream fixtures; no live credentials or clients."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from tests.conftest import NOW
from tests.fakes import FakeProvider
from tests.fakes.openviking import OpenVikingTransport
from vessel.config import DreamConfig, InstanceConfig
from vessel.core.budget import Budget
from vessel.core.dream import Dreamer, DreamMaterial
from vessel.core.state import StateStore
from vessel.memory.openviking import OpenVikingClient
from vessel.types import ChatResult, Json, Scope

ROOT_URI = "viking://user/example/memories/example/"
PEERS = "viking://user/example/peers/"


def build_dream(directory: Path, config: InstanceConfig, *, script: list[ChatResult | Exception] | None = None,
                files: dict[str, str] | None = None, dry_run: bool = False,
                should_stop: Callable[[], bool] = lambda: False) -> SimpleNamespace:
    config = replace(config, memory={"kind": "openviking"}, dream=DreamConfig(enabled=True, task_wait_seconds=0,
        impression_prices={"in_per_mtok": 2, "out_per_mtok": 4, "embedding_per_mtok": 1}))
    store = StateStore(directory, dry_run=dry_run)
    transport = OpenVikingTransport(files)
    client = OpenVikingClient({"url": "https://ov.example.invalid", "root_uri": ROOT_URI}, "fictional-key", transport)
    provider = FakeProvider(script or [ChatResult('{"add":[],"update":[],"delete":[]}', cost_usd=0.1)])
    budget = Budget(store, config.usd_per_month, config.zone)
    dreamer = Dreamer(config, client, provider, budget, store, clock=lambda: NOW, should_stop=should_stop)
    return SimpleNamespace(config=config, store=store, transport=transport, client=client, provider=provider,
                           budget=budget, dreamer=dreamer, material=DreamMaterial(store))


def add_material(run: SimpleNamespace, text: str = "recent experience") -> None:
    run.material.append(Scope("main"), [{"text": text}], [{"role": "assistant", "content": "A reply"}], NOW, "default", 1)


def habit(identity: str = "h0001", *, category: str = "conversation", strength: int = 2,
          text: str = "You tend to listen.", stamp: str | None = None) -> Json:
    return {"id": identity, "category": category, "strength": strength, "text": text,
            "created_at": stamp or NOW.isoformat(), "updated_at": stamp or NOW.isoformat()}


def completed(prompt: int = 100, completion: int = 50, embedding: int = 10) -> Json:
    return {"status": "completed", "token_usage": {"llm": {"prompt_tokens": prompt, "completion_tokens": completion},
            "embedding": {"total_tokens": embedding}}}
