"""Synthetic X fixtures sharing the project's socket-free transport."""

from datetime import timedelta
from pathlib import Path

from tests.conftest import NOW
from tests.fakes.transport import FakeTransport
from vessel.adapters.x import XAdapter
from vessel.core.state import write_json
from vessel.types import Json

ACCESS = "fictional-access-marker"
REFRESH = "fictional-refresh-marker"
SECRET = "fictional-client-secret-marker"
CLIENT = "fictional-client-id"


def settings(**overrides: object) -> Json:
    return {"kind": "x", "account_id": "1000002", "client_id_env": "EXAMPLE_X_CLIENT_ID",
            "client_secret_env": "EXAMPLE_X_CLIENT_SECRET", "base_url": "https://x.example.invalid",
            "authorize_url": "https://x.example.invalid/authorize", "redirect_uri": "https://x.example.invalid/callback",
            "poll": {"mention_page_size": 5}, **overrides}


def tokens(path: Path, *, remaining: int = 7200, **overrides: object) -> None:
    write_json(path / "x_tokens.json", {"access_token": ACCESS, "refresh_token": REFRESH,
        "expires_at": (NOW + timedelta(seconds=remaining)).isoformat(), "scope": "tweet.read dm.read", **overrides})


def adapter(path: Path, transport: FakeTransport, **overrides: object) -> XAdapter:
    tokens(path)
    return XAdapter(settings(**overrides), path, CLIENT, SECRET, transport, clock=lambda: NOW)


def post(identity: str = "2000001", **overrides: object) -> Json:
    return {"id": identity, "author_id": "1000003", "text": "example post", "created_at": NOW.isoformat(),
            "conversation_id": identity, **overrides}
