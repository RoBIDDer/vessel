"""Platform factory; only enabled adapters need resolved credentials."""

from pathlib import Path

from vessel.config import resolve_secret
from vessel.fakes import FakeAdapter
from vessel.http import Transport
from vessel.interfaces import Adapter
from vessel.types import Json


def build_adapter(name: str, settings: Json, data_dir: Path, transport: Transport | None = None) -> Adapter:
    if settings["kind"] == "fake":
        prices = settings.get("prices", {})
        return FakeAdapter(name, write_price=prices.get("write", 0), read_price=prices.get("read", 0),
                           poll_price=prices.get("poll", 0))
    if settings["kind"] == "x" and name == "x":
        from vessel.adapters.x import XAdapter

        return XAdapter(settings, data_dir, resolve_secret(settings["client_id_env"]),
                        resolve_secret(settings["client_secret_env"]), transport)
    raise ValueError("Unsupported adapter kind or platform name")
