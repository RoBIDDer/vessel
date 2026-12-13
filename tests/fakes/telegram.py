"""Fictional Telegram fixtures layered over the shared offline transport."""

from __future__ import annotations

from pathlib import Path

from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from vessel.adapters.telegram import TelegramAdapter
from vessel.config import adapter_config
from vessel.http import HttpResponse
from vessel.types import Json

TOKEN = "2000000:fictional-telegram-token"
PERSON = "2000002"
OWNER = "2000001"
PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR\x00\x00\x00\x02\x00\x00\x00\x03fictional"


def settings(**overrides: object) -> Json:
    return adapter_config("telegram", {"kind": "telegram", "token_env": "EXAMPLE_TELEGRAM_TOKEN", **overrides})


def ok(result: object) -> HttpResponse:
    return response({"ok": True, "result": result})


def message(identity: int = 1, *, person: str = PERSON, **overrides: object) -> Json:
    return {"message_id": identity, "date": int(NOW.timestamp()) + identity,
            "chat": {"id": int(person), "type": "private"},
            "from": {"id": int(person), "is_bot": False, "first_name": "Example", "last_name": "Person", "username": "example_person"},
            "text": f"private-body-{identity}", **overrides}


def update(identity: int = 1, *, item: Json | None = None, person: str = PERSON) -> Json:
    return {"update_id": identity, "message": message(identity, person=person) if item is None else item}


def adapter(path: Path, transport: FakeTransport, **kwargs: object) -> TelegramAdapter:
    return TelegramAdapter(settings(), path, TOKEN, transport, clock=lambda: NOW, **kwargs)
