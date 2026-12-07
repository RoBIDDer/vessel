from __future__ import annotations

import base64
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

import vessel.__main__ as entry
import vessel.adapters.x.auth as auth_module
from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import ACCESS, CLIENT, REFRESH, SECRET, adapter, settings, tokens
from tests.test_config import sample, save
from vessel.adapters.x.auth import SCOPES, TokenLock, XAuth
from vessel.adapters.x.client import XClient, XError
from vessel.core.state import DataLock, StateStore, write_json
from vessel.http import HttpResponse, TransportError


def auth(path: Path, transport: FakeTransport) -> XAuth:
    return XAuth(settings(), path, CLIENT, SECRET, transport, clock=lambda: NOW)


def callback(manager: XAuth, **overrides: str) -> str:
    pending = json.loads(manager.pending_path.read_text(encoding="utf-8"))
    return "https://x.example.invalid/callback?" + urlencode({"state": pending["state"], "code": "fictional-code", **overrides})


def test_pkce_and_paste_atomic_private_credentials(tmp_path: Path) -> None:
    transport = FakeTransport([response({"access_token": ACCESS, "refresh_token": REFRESH, "scope": SCOPES})])
    manager = auth(tmp_path, transport)
    url = manager.init()
    pending = json.loads(manager.pending_path.read_text(encoding="utf-8"))
    params = parse_qs(urlsplit(url).query)
    expected = base64.urlsafe_b64encode(hashlib.sha256(pending["verifier"].encode("ascii")).digest()).decode().rstrip("=")
    assert params == {"response_type": ["code"], "client_id": [CLIENT], "redirect_uri": [settings()["redirect_uri"]],
        "scope": [SCOPES], "state": [pending["state"]], "code_challenge": [expected], "code_challenge_method": ["S256"]}
    assert 43 <= len(pending["verifier"]) <= 96 and len(SCOPES.split()) == 9
    assert manager.paste(callback(manager)) == SCOPES
    assert not manager.pending_path.exists()
    saved = json.loads(manager.path.read_text(encoding="utf-8"))
    assert saved["expires_at"] == (NOW + timedelta(seconds=7200)).isoformat()
    method, url, headers, body, _ = transport.calls[0]
    assert method == "POST" and url == "https://x.example.invalid/2/oauth2/token"
    assert headers["Authorization"] == "Basic " + base64.b64encode(f"{CLIENT}:{SECRET}".encode()).decode()
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    fields = parse_qs(body.decode())
    assert fields["grant_type"] == ["authorization_code"] and fields["code_verifier"] == [pending["verifier"]]
    assert fields["client_id"] == [CLIENT] and fields["redirect_uri"] == [settings()["redirect_uri"]]
    if os.name != "nt":
        assert manager.path.stat().st_mode & 0o777 == 0o600
        assert manager.lock_path.stat().st_mode & 0o777 == 0o600
    assert not list(tmp_path.glob(".x_tokens.json.*"))


@pytest.mark.parametrize("params", [{"state": "wrong"}, {"error": "access_denied"}])
def test_paste_rejects_state_and_error_without_http(tmp_path: Path, params: dict[str, str]) -> None:
    transport = FakeTransport([])
    manager = auth(tmp_path, transport)
    manager.init()
    with pytest.raises(ValueError):
        manager.paste(callback(manager, **params))
    assert not transport.calls and manager.pending_path.exists() and not manager.path.exists()
    if os.name != "nt":
        assert manager.pending_path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("remaining,refresh", [(121, False), (120, True), (0, True)])
@pytest.mark.parametrize("rotate", [False, True])
def test_refresh_boundary_basic_and_preserved_or_rotated_refresh(tmp_path: Path, remaining: int, refresh: bool, rotate: bool) -> None:
    tokens(tmp_path, remaining=remaining)
    reply = {"access_token": "fictional-new-access", "expires_in": 3600}
    if rotate:
        reply["refresh_token"] = "fictional-new-refresh"
    transport = FakeTransport([response(reply)])
    manager = auth(tmp_path, transport)
    assert manager.token() == ("fictional-new-access" if refresh else ACCESS)
    assert len(transport.calls) == int(refresh)
    if refresh:
        fields = parse_qs(transport.calls[0][3].decode())
        assert fields == {"grant_type": ["refresh_token"], "refresh_token": [REFRESH], "client_id": [CLIENT]}
        assert transport.calls[0][2]["Authorization"].startswith("Basic ")
        saved = json.loads(manager.path.read_text(encoding="utf-8"))
        assert saved["refresh_token"] == ("fictional-new-refresh" if rotate else REFRESH)


def test_refresh_reloads_tokens_after_acquiring_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tokens(tmp_path, remaining=0)
    transport = FakeTransport([])
    manager = auth(tmp_path, transport)
    enter = TokenLock.__enter__

    def replaced(lock: TokenLock) -> TokenLock:
        result = enter(lock)
        tokens(tmp_path, access_token="fictional-other-process-access")
        return result

    monkeypatch.setattr(TokenLock, "__enter__", replaced)
    assert manager.token() == "fictional-other-process-access"
    assert not transport.calls


def test_new_credentials_saved_before_business_request_even_in_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    tokens(tmp_path, remaining=0)
    store = StateStore(tmp_path, dry_run=True)
    store.save()
    transport = FakeTransport([response({"access_token": "fictional-new-access", "refresh_token": "fictional-new-refresh"}), response({"data": []})])
    request = transport.request

    def observed(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> HttpResponse:
        if not url.endswith("/oauth2/token"):
            saved = json.loads(platform.auth.path.read_text(encoding="utf-8"))
            assert saved["refresh_token"] == "fictional-new-refresh"
            assert headers["Authorization"] == "Bearer " + saved["access_token"]
        return request(method, url, headers, body, timeout)

    monkeypatch.setattr(transport, "request", observed)
    platform.auth.transport = transport
    platform.client.request("GET", "/2/users/me")
    assert not store.path.exists() and len(transport.calls) == 2


def test_failed_credential_write_prevents_business_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tokens(tmp_path, remaining=0)
    transport = FakeTransport([response({"access_token": "fictional-new-access"})])
    manager = auth(tmp_path, transport)

    def fail_write(*args: object) -> None:
        raise OSError("simulated disk failure")

    monkeypatch.setattr(auth_module, "write_json", fail_write)
    with pytest.raises(OSError):
        XClient(manager).request("GET", "/2/users/me")
    assert len(transport.calls) == 1
    assert json.loads(manager.path.read_text(encoding="utf-8"))["access_token"] == ACCESS


@pytest.mark.parametrize("second", [200, 401])
def test_401_refresh_and_retry_once(tmp_path: Path, second: int) -> None:
    tokens(tmp_path)
    transport = FakeTransport([response({}, 401), response({"access_token": "fictional-new-access"}), response({}, second)])
    client = XClient(auth(tmp_path, transport))
    if second == 401:
        with pytest.raises(XError) as caught:
            client.request("GET", "/2/users/me")
        assert caught.value.status == 401
    else:
        assert client.request("GET", "/2/users/me") == {}
    assert len(transport.calls) == 3
    assert transport.calls[0][1] == transport.calls[2][1]
    assert transport.calls[2][2]["Authorization"] == "Bearer fictional-new-access"


def test_client_sanitizes_body_and_exception_and_unparsable(tmp_path: Path) -> None:
    tokens(tmp_path)
    body = f"{ACCESS} {REFRESH} {SECRET} " + "z" * 2100
    transport = FakeTransport([HttpResponse(403, {}, body.encode()), HttpResponse(200, {}, b"[]"), TransportError(SECRET)])
    client = XClient(auth(tmp_path, transport))
    for index in range(3):
        with pytest.raises(XError) as caught:
            client.request("GET", "/2/users/me")
        error = caught.value
        assert all(secret not in error.says + str(error) for secret in (ACCESS, REFRESH, SECRET))
        assert len(error.says) <= 2000
        if index == 0:
            assert error.says.count("[redacted]") == 3 and "redacted" not in str(error)
        elif index == 1:
            assert error.unparsable and error.status == 200
        else:
            assert error.status is None and error.says == "no response from X (TransportError)"


def test_auth_cli_stdin_status_and_missing_variables(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    data = sample()
    data["adapters"]["x"] = settings()
    save(tmp_path, data)
    args = ["--instance", str(tmp_path)]
    for name in ("EXAMPLE_X_CLIENT_ID", "EXAMPLE_X_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert entry.main(["x-auth", "init", *args]) == 2
    assert "EXAMPLE_X_CLIENT_SECRET" in capsys.readouterr().out
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    transport = FakeTransport([response({"access_token": ACCESS, "refresh_token": REFRESH, "scope": SCOPES})])
    manager = auth(tmp_path / "data", transport)
    monkeypatch.setattr(entry, "XAuth", lambda *args: manager)
    with DataLock(tmp_path / "data"):
        assert entry.main(["x-auth", "init", *args]) == 0
        monkeypatch.setattr(entry.sys, "stdin", io.StringIO(callback(manager) + "\n"))
        assert entry.main(["x-auth", "paste", *args]) == 0
        assert entry.main(["x-auth", "status", *args]) == 0
    output = capsys.readouterr().out
    assert "Authorized; scope: " in output and "7200" in output and SCOPES in output
    assert all(value not in output for value in (ACCESS, REFRESH, SECRET, "fictional-code"))
    assert not (tmp_path / "data/state.json").exists()


def test_missing_tokens_and_refresh_4xx_are_auth_failures(tmp_path: Path) -> None:
    transport = FakeTransport([response({"error": "invalid_grant"}, 400)])
    manager = auth(tmp_path, transport)
    assert "X: no token file" in manager.status()
    with pytest.raises(XError) as missing:
        manager.token()
    assert missing.value.auth_failed and missing.value.says == "no X tokens; run x-auth"
    tokens(tmp_path, remaining=0)
    with pytest.raises(XError) as failed:
        manager.token()
    assert failed.value.auth_failed and failed.value.status == 400


def test_paste_cli_reports_status_and_platform_body_with_all_exchange_secrets_redacted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    data = sample()
    data["adapters"]["x"] = settings()
    save(tmp_path, data)
    transport = FakeTransport([])
    manager = auth(tmp_path / "data", transport)
    tokens(tmp_path / "data")
    manager.read_tokens()
    manager.init()
    pending = json.loads(manager.pending_path.read_text(encoding="utf-8"))
    basic = base64.b64encode(f"{CLIENT}:{SECRET}".encode()).decode()
    values = (ACCESS, REFRESH, SECRET, CLIENT, "fictional-code", pending["verifier"], basic)
    transport.responses.append(response({"error": "invalid_grant", "detail": "callback mismatch " + " ".join(values)}, 400))
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    monkeypatch.setattr(entry, "XAuth", lambda *args: manager)
    monkeypatch.setattr(entry.sys, "stdin", io.StringIO(callback(manager) + "\n"))
    with DataLock(tmp_path / "data"):
        assert entry.main(["x-auth", "paste", "--instance", str(tmp_path)]) == 1
    output = capsys.readouterr().out
    assert "HTTP 400" in output and "invalid_grant" in output and "callback mismatch" in output
    assert "[redacted]" in output and all(value not in output for value in values)
    assert manager.pending_path.exists() and len(transport.calls) == 1
