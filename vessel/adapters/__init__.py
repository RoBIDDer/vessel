"""Platform factory; only enabled adapters need resolved credentials."""

from pathlib import Path

from vessel.config import adapter_config, resolve_secret
from vessel.fakes import FakeAdapter
from vessel.http import Transport
from vessel.interfaces import Adapter
from vessel.types import Json


def build_adapter(name: str, settings: Json, data_dir: Path, transport: Transport | None = None) -> Adapter:
    if settings["kind"] == "fake":
        prices = settings.get("prices", {})
        return FakeAdapter(name, write_price=prices.get("write", 0), read_price=prices.get("read", 0),
                           poll_price=prices.get("poll", 0), watch_minutes=settings.get("watch_minutes", 1))
    if settings["kind"] == "bilibili" and name == "bilibili":
        from vessel.adapters.bilibili import BilibiliAdapter

        return BilibiliAdapter(adapter_config(name, settings), data_dir, transport)
    if settings["kind"] == "telegram":
        from vessel.adapters.telegram import TelegramAdapter

        settings = adapter_config(name, settings)
        return TelegramAdapter(settings, data_dir, resolve_secret(settings["token_env"]), transport)
    if settings["kind"] == "x" and name == "x":
        from vessel.adapters.x import XAdapter, XBrowserAdapter, XHybridAdapter

        if settings.get("mode", "api") == "browser":
            settings = adapter_config(name, settings)
            browser = XBrowserAdapter(settings, transport=transport)
            if "client_id_env" not in settings:
                return browser
            api = XAdapter(settings, data_dir, resolve_secret(settings["client_id_env"]),
                           resolve_secret(settings["client_secret_env"]), transport)
            return XHybridAdapter(browser, api)
        return XAdapter(settings, data_dir, resolve_secret(settings["client_id_env"]),
                        resolve_secret(settings["client_secret_env"]), transport)
    raise ValueError("Unsupported adapter kind or platform name")
