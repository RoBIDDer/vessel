"""Offline credential, QR exchange, multi-header transport and CLI coverage."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from email.message import Message
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW
from tests.fakes.bilibili import DEVICE, LOGIN, SESS, SETTINGS, UID, nav, ok, platform, save_login
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport, response
from vessel import http
from vessel.adapters.bilibili.auth import credentials, days_remaining, is_expired, masked_uid
from vessel.adapters.bilibili.client import BilibiliError, HEADERS
from vessel.config import InstanceConfig
from vessel.core.state import atomic_write
from vessel.http import HttpResponse, TransportError, UrllibTransport


QR_URL = "https://qr.example.invalid/login?key=fictional"
COOKIES = (f"SESSDATA={SESS}; Path=/; Max-Age=172800; HttpOnly", "bili_jct=discard-this",
           f"DedeUserID={UID}; Path=/", "unrelated=discard-too")
GENERATE = ok({"url": QR_URL, "qrcode_key": "key+one/two"})


@pytest.mark.parametrize("status", [200, 403])
def test_urllib_preserves_separate_cookie_headers(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    assert HttpResponse(200, {}, b"").set_cookies == ()
    headers = Message()
    for value in COOKIES:
        headers["Set-Cookie"] = value

    class Reply(BytesIO):
        code = status

    def opened(request: object, timeout: float) -> Reply:
        if status == 403:
            raise HTTPError("https://api.example.invalid", status, "denied", headers, BytesIO(b"{}"))
        result = Reply(b"{}")
        result.headers = headers
        return result

    monkeypatch.setattr(http, "build_opener", lambda *args: SimpleNamespace(open=opened))
    result = UrllibTransport().request("GET", "https://api.example.invalid", {}, None, 3)
    assert result.status == status and result.set_cookies == COOKIES
    assert result.headers["set-cookie"] == COOKIES[-1]


def test_login_poll_atomic_private_allowlist_and_fingerprint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    timer = EventClock()
    transport = FakeTransport([GENERATE, ok({"code": 86101}), ok({"code": 86090}), ok({"code": 86090}),
                               ok({"code": 0}, cookies=COOKIES), ok({"b_3": DEVICE, "b_4": "unused"})])
    bot = platform(tmp_path, transport, timer=timer, max_requests_per_wake=1)
    lines: list[str] = []
    writes = []
    real_replace = os.replace

    def record(src: Path, dst: Path) -> None:
        assert src.parent == dst.parent and src != dst and dst.name == LOGIN
        if os.name != "nt":
            assert stat.S_IMODE(src.stat().st_mode) == 0o600
        writes.append(src.read_text(encoding="utf-8"))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", record)
    assert bot.auth.login(lines.append, sleep=timer.sleep)
    assert timer.sleeps == [2, 2, 2, 2, 1]
    assert sum("scanned" in line for line in lines) == 1
    assert QR_URL in lines and "long-term login" in lines[0] and "█" in lines[1]
    assert transport.calls[0][1].endswith("/qrcode/generate?source=main-fe-header")
    assert all(url.endswith("/qrcode/poll?qrcode_key=key%2Bone%2Ftwo&source=main-fe-header")
               for _, url, *_ in transport.calls[1:5])
    assert transport.calls[-1][1].endswith("/x/frontend/finger/spi")
    assert all(method == "GET" and headers == HEADERS and body is None
               for method, _, headers, body, _ in transport.calls)
    assert bot.client.requests_used == 0
    expected = {"sessdata": SESS, "dedeuserid": UID, "buvid3": DEVICE,
                "expires_at": (NOW + timedelta(days=2)).isoformat(), "logged_in_at": NOW.isoformat()}
    assert bot.auth.load() == expected == json.loads(writes[0])
    assert len(writes) == 1 and list(tmp_path.iterdir()) == [tmp_path / LOGIN]
    assert not any(item in writes[0] or item in repr(bot.auth.load()) or item in repr(bot.client._secrets)
                   for item in ("bili_jct", "discard-this", "discard-too", "unused"))
    if os.name != "nt":
        assert stat.S_IMODE(bot.auth.path.stat().st_mode) == 0o600
    assert not bot.data and not (tmp_path / "state.json").exists()
    assert bot.auth.logout() and bot.auth.load() is None and not bot.auth.logout()


def test_cookie_expiration_dates_masks_and_stripping(tmp_path: Path) -> None:
    header = "SESSDATA=value==; Path=/; Expires=Sun, 06 Dec 2026 14:00:00 +0800"
    cred = credentials((header, *COOKIES[1:], "buvid3=example-device"), NOW)
    assert cred["expires_at"] == (NOW + timedelta(days=2)).isoformat()
    assert cred["sessdata"] == "value==" and cred["buvid3"] == "example-device"
    assert days_remaining(cred, NOW + timedelta(seconds=1)) == 1
    assert not is_expired(cred, NOW) and is_expired(cred, NOW + timedelta(days=2))
    assert days_remaining(cred, NOW + timedelta(days=3)) == 0
    assert days_remaining(credentials((header + "; Max-Age=0",), NOW), NOW) == 0
    forever = credentials(("SESSDATA=a",), NOW)
    assert days_remaining(forever, NOW) is None and not is_expired(forever, NOW)
    assert masked_uid(UID) == "***5678" and masked_uid("1234") == masked_uid("") == "****"
    save_login(tmp_path, bili_jct="discard", extra="example")
    assert set(platform(tmp_path, FakeTransport([])).auth.load()) == set(cred)


@pytest.mark.parametrize("bad", ["{", "null", "[]", "{}", '{"sessdata":1}', '{"sessdata":" "}',
    '{"sessdata":"private-example","expires_at":"invalid"}',
    '{"sessdata":"private-example","expires_at":"2026-12-12T12:00:00"}',
    '{"sessdata":"private-example","expires_at":5}', '{"sessdata":"abc; bili_jct=other"}'])
def test_bad_login_file_is_ignored_without_logging_contents(
        tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: str) -> None:
    auth = platform(tmp_path, FakeTransport([])).auth
    assert auth.load() is None
    atomic_write(auth.path, bad)
    with caplog.at_level(logging.INFO):
        assert auth.load() is None
    assert "action=bilibili_login_invalid" in caplog.text and "private-example" not in caplog.text
    assert auth.path.read_text(encoding="utf-8") == bad


@pytest.mark.parametrize("code,reason", [(86038, "expired"), (99999, "Unknown"), (86101, "timed out")])
def test_expiry_unknown_and_timeout_preserve_previous_file(tmp_path: Path, code: int, reason: str) -> None:
    save_login(tmp_path)
    transport = FakeTransport([GENERATE, ok({"code": code})])
    timer = EventClock()
    auth = platform(tmp_path, transport, timer=timer).auth
    original = auth.path.read_bytes()
    lines: list[str] = []
    assert not auth.login(lines.append, sleep=timer.sleep, timeout_seconds=3)
    assert reason in lines[-1] and auth.path.read_bytes() == original
    assert len(transport.calls) == 2 and timer.at <= 3


@pytest.mark.parametrize("cookies", [(), ("SESSDATA=; Max-Age=0",), ("bili_jct=ignored",)])
def test_missing_session_never_persists(tmp_path: Path, cookies: tuple[str, ...]) -> None:
    transport = FakeTransport([GENERATE, ok({"code": 0}, cookies=cookies)])
    timer = EventClock()
    auth = platform(tmp_path, transport, timer=timer).auth
    with pytest.raises(ValueError, match="session cookie"):
        auth.login(lambda line: None, sleep=timer.sleep)
    assert not auth.path.exists() and len(transport.calls) == 2


@pytest.mark.parametrize("risk", [True, False])
def test_missing_device_is_best_effort_except_risk_control(tmp_path: Path, risk: bool) -> None:
    transport = FakeTransport([GENERATE, ok({"code": 0}, cookies=COOKIES),
                               response({"code": -352}) if risk else TransportError("offline")])
    timer = EventClock()
    auth = platform(tmp_path, transport, timer=timer).auth
    if risk:
        with pytest.raises(BilibiliError) as raised:
            auth.login(lambda line: None, sleep=timer.sleep)
        assert raised.value.risk_control and not auth.path.exists()
    else:
        assert auth.login(lambda line: None, sleep=timer.sleep)
        assert auth.load()["buvid3"] == ""


@pytest.mark.parametrize("mode,days,phrase", [
    ("valid", 30, "expires in 30 days"), ("valid", 14, "expires soon"), ("valid", 1, "expires soon"),
    ("valid", None, "logged in as"), ("missing", None, "not logged in"), ("broken", None, "not logged in"),
    ("expired", 0, "login expired"), ("revoked", 50, "login expired"),
])
def test_check_single_read_only_nav(tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str], mode: str, days: int | None, phrase: str) -> None:
    if mode == "broken":
        atomic_write(tmp_path / LOGIN, "{")
    elif mode != "missing":
        save_login(tmp_path, days)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    transport = FakeTransport([nav(mode == "valid")])
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform(tmp_path, transport))
    selected = replace(config, adapters={"bilibili": SETTINGS})
    assert entry.check_instance(selected, tmp_path, skip_model=True, skip_memory=True) == 0
    out = capsys.readouterr().out
    assert phrase in out and all(secret not in out for secret in (SESS, UID, DEVICE))
    if mode == "valid":
        assert "Bilibili: logged in as Example viewer (***5678)" in out
        assert ("expires soon" in out) == (days is not None and days <= 14)
        assert ("expires in" in out) == (days is not None)
    else:
        assert f"vessel bilibili-auth login --data {tmp_path}" in out
    assert len(transport.calls) == 1 and transport.calls[0][1].endswith("/x/web-interface/nav")
    assert ("Cookie" in transport.calls[0][2]) == (mode in {"valid", "revoked"})
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("failure", [TransportError(SESS), response({}, 412), response({"code": -352}),
                                     response({"code": -412, "message": DEVICE}), ok({}),
                                     ok({"wbi_img": {"img_url": "bad", "sub_url": ""}})])
def test_check_failure_and_skip(tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
                                capsys: pytest.CaptureFixture[str], failure: Exception | HttpResponse) -> None:
    save_login(tmp_path)
    before = (tmp_path / LOGIN).read_bytes()
    transport = FakeTransport([failure])
    monkeypatch.setattr(entry, "build_adapter", lambda *args: platform(tmp_path, transport))
    selected = replace(config, adapters={"bilibili": SETTINGS})
    disabled = replace(config, adapters={"bilibili": {**SETTINGS, "enabled": False}})
    assert entry.check_instance(disabled, tmp_path, skip_model=True, skip_memory=True) == 0
    assert entry.check_instance(selected, tmp_path, skip_model=True, skip_memory=True, skip_platform=True) == 0
    assert not transport.calls
    assert entry.check_instance(selected, tmp_path, skip_model=True, skip_memory=True) == 1
    out = capsys.readouterr().out
    assert "Bilibili: check failed;" in out and SESS not in out and DEVICE not in out
    assert before == (tmp_path / LOGIN).read_bytes() and len(transport.calls) == 1


def test_cli_login_status_logout_and_configuration(tmp_path: Path, config: InstanceConfig,
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    directory = tmp_path / "selected"
    selected = replace(config, adapters={})
    flags = ["--instance", str(tmp_path), "--data", str(directory)]
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    assert entry.main(["bilibili-auth", "status", *flags]) == 1
    selected = replace(config, adapters={"bilibili": SETTINGS})
    transport = FakeTransport([GENERATE, ok({"code": 86038}), GENERATE, ok({"code": 0}),
                               GENERATE, ok({"code": 0}, cookies=(*COOKIES, f"buvid3={DEVICE}")),
                               nav(), nav(False), nav(False)])
    monkeypatch.setattr(entry, "build_adapter", lambda name, settings, path: platform(path, transport))
    assert entry.main(["bilibili-auth", "login", *flags]) == 1
    assert entry.main(["bilibili-auth", "login", *flags]) == 1
    assert not directory.exists()
    assert entry.main(["bilibili-auth", "login", *flags]) == 0
    saved = (directory / LOGIN).read_bytes()
    assert entry.main(["bilibili-auth", "status", *flags]) == 0
    assert entry.main(["bilibili-auth", "status", *flags]) == 0
    assert saved == (directory / LOGIN).read_bytes()
    assert entry.main(["bilibili-auth", "logout", *flags]) == 0
    assert not (directory / LOGIN).exists()
    assert entry.main(["bilibili-auth", "status", *flags]) == 0
    out = capsys.readouterr().out
    assert "Bilibili: logged in as Example viewer (***5678); expires in 2 days" in out
    assert "Bilibili: login expired" in out and "Bilibili: not logged in" in out
    assert len(transport.calls) == 9 and all(secret not in out for secret in (SESS, UID, DEVICE, "discard-this"))
