"""socket-free contracts for encrypted private conversations."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

import vessel
import vessel.__main__ as cli
from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes.chat_crypto import FakeChatCrypto
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import CLIENT, SECRET, adapter, post, settings, tokens
from tests.test_config import sample, save
from tests.test_sessions import reply
from vessel.adapters.x.adapter import XAdapter
from vessel.adapters.x.chat import CHUNK_SIZE, dimensions
from vessel.adapters.x.chat_crypto import ChatCryptoError, XdkChatCrypto
import vessel.adapters.x.chat_crypto as crypto_module
from vessel.config import ConfigError, load_config
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, Json, PollResult, Scope, ToolCall

CONVERSATION = "1000002:1000003"
API_CONVERSATION = "1000002-1000003"
SCOPE = Scope("dm", "x", CONVERSATION, "1000003")
ENV = {"chat_keys_env": "EXAMPLE_CHAT_KEYS", "chat_key_version_env": "EXAMPLE_CHAT_VERSION"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0\0\0\rIHDR" + b"\0\0\0\1\0\0\0\1"


def public(version: str = "1") -> HttpResponse:
    return response({"data": [{"public_key_version": version, "public_key": "fake-public-key"}]})


def message(identity: str = "3000001", **changes: object) -> Json:
    return {"id": identity, "sequence_id": identity, "sender_id": "1000003", "conversation_id": CONVERSATION,
            "created_at": NOW.isoformat(), "text": "private &amp; text", "images": [], "verified": True, **changes}


def encrypted(identity: str = "3000001", **changes: object) -> Json:
    return {"id": identity, "sender_id": "1000003", "created_at": NOW.isoformat(), "encoded_event": "encoded-" + identity, **changes}


def conversations(*items: Json, **meta: object) -> HttpResponse:
    return response({"data": list(items), "meta": {"has_more": False, **meta}})


def conversation(identity: str = CONVERSATION, **changes: object) -> Json:
    participants = [user for user in identity.replace("-", ":").split(":") if user != "1000002"]
    return {"id": identity, "type": "direct", "participant_ids": participants, **changes}


def message_request(**changes: object) -> Json:
    return {"conversation_id": API_CONVERSATION, "sender_id": "1000003",
            "conversation_key_events": [], "encoded_message_create_event": "encoded-3000001",
            "message_events": ["encoded-3000001"], "has_more_events": False, **changes}


def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[HttpResponse | Exception],
             crypto: FakeChatCrypto | None = None, **changes: object) -> tuple[XAdapter, FakeTransport, FakeChatCrypto]:
    monkeypatch.setenv("EXAMPLE_CHAT_KEYS", "fictional-chat-keys")
    monkeypatch.setenv("EXAMPLE_CHAT_VERSION", "1")
    tokens(tmp_path)
    transport = FakeTransport(replies)
    fake = crypto if crypto is not None else FakeChatCrypto()
    x = XAdapter(settings(**ENV, **changes), tmp_path, CLIENT, SECRET, transport, clock=lambda: NOW, chat_crypto=fake)
    timer = EventClock()
    x.chat.clock, x.chat.sleep = timer.now, timer.sleep
    return x, transport, fake


def poll(x: XAdapter, **changes: object) -> PollResult:
    return x.poll({"streams": ["dms"], "data": x.data, "max_cost": 100, **changes})


def send(text: str = "reply", images: list[str] | None = None) -> ToolCall:
    return ToolCall("send", "x_dm_reply", {"text": text, "images": images or [],
                                           "recipient_id": SCOPE.user_id, "conversation_id": CONVERSATION})


def query(transport: FakeTransport, index: int) -> Json:
    return parse_qs(urlsplit(transport.calls[index][1]).query)


@pytest.mark.parametrize("change", [{"chat_keys_env": "EXAMPLE_CHAT_KEYS"}, {"chat_key_version_env": "EXAMPLE_CHAT_VERSION"},
                                     {**ENV, "chat_keys_env": "bad-name"}])
def test_chat_configuration_is_paired(tmp_path: Path, change: Json) -> None:
    data = sample()
    data["adapters"]["x"] = settings(**change)
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_only_run_requires_chat_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    data = sample()
    data["adapters"]["x"] = settings(**ENV)
    directory = save(tmp_path, data)
    config = load_config(directory)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    monkeypatch.delenv("EXAMPLE_CHAT_KEYS", raising=False)
    monkeypatch.delenv("EXAMPLE_CHAT_VERSION", raising=False)
    assert cli.required_secrets(config, adapters=True) == ["EXAMPLE_CHAT_KEYS", "EXAMPLE_CHAT_VERSION"]
    assert cli.required_secrets(config, adapters=True, chat=False) == []
    assert cli.main(["run", "--instance", str(directory), "--data", str(tmp_path / "runtime"), "--once"]) == 1
    assert cli.main(["check", "--instance", str(directory), "--data", str(tmp_path / "runtime"),
                     "--skip-model", "--skip-memory", "--skip-platform"]) == 0
    assert cli.x_auth_command(config, tmp_path / "runtime", "status", None) == 0
    assert "fictional-chat-keys" not in capsys.readouterr().out


def test_instance_import_does_not_require_chat_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.fakes.openviking import OpenVikingTransport
    from tests.test_instance_store import source

    data = sample()
    data["memory"] = {}
    data["adapters"]["x"] = settings(**ENV)
    save(tmp_path, data)
    monkeypatch.delenv("EXAMPLE_CHAT_KEYS", raising=False)
    monkeypatch.delenv("EXAMPLE_CHAT_VERSION", raising=False)
    assert source(OpenVikingTransport()).import_instance(tmp_path) == []


def test_disabled_chat_never_imports_sdk_or_polls_private(tmp_path: Path, caplog: pytest.LogCaptureFixture,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    caplog.set_level(logging.INFO)
    monkeypatch.delitem(sys.modules, "chat_xdk", raising=False)
    x = adapter(tmp_path, FakeTransport([]))
    assert vessel.__version__ == "0.19.0" and "chat_xdk" not in sys.modules
    assert x.conversation_tools() == []
    assert poll(x).events == () and not x.auth.transport.calls
    assert caplog.text.count("action=x_chat_disabled reason=no_keys") == 1


def test_injected_crypto_is_lazy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "chat_xdk", raising=False)
    x, _, crypto = platform(tmp_path, monkeypatch, [])
    assert x.conversation_tools() and not crypto.calls and "chat_xdk" not in sys.modules


def test_microsecond_poll_returns_mentions_and_chat_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime.fromisoformat("2026-12-06T23:35:59.183637+00:00")
    fake = FakeChatCrypto({"encoded-3000001": message(created_at=now.isoformat())})
    x, transport, _ = platform(tmp_path, monkeypatch, [response({"data": [post(created_at=now.isoformat())]}),
        public(), conversations(conversation())], fake)
    x.clock = x.auth.clock = lambda: now
    tokens(tmp_path, expires_at=(now + timedelta(hours=2)).isoformat())
    result = poll(x, streams=["mentions", "dms"])
    assert result.reached_cursor and [item.event_id for item in result.events] == ["2000001"]
    assert [item.kind for item in result.events] == ["mention"]
    assert query(transport, 2)["unread_only"] == ["true"]
    assert "start_time" not in query(transport, 2)
    assert x.data["chat"]["synced_at"] == now.isoformat()
    assert x.data["chat"]["first_sync_start"] == "2026-12-05T23:35:59.183637+00:00"
    assert len(transport.calls) == 3 and not transport.responses


@pytest.mark.parametrize("saved", ["2026-12-05T23:35:59.183637+00:00",
                                  "2026-12-06T07:35:59.183637+08:00",
                                  "2026-12-05T18:05:59.183637-05:30"])
@pytest.mark.parametrize("resume", [False, True])
def test_saved_chat_times_do_not_limit_unread_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                     saved: str, resume: bool) -> None:
    now = datetime.fromisoformat("2026-12-06T23:35:59.183637+00:00")
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(conversation())])
    x.clock = x.auth.clock = lambda: now
    tokens(tmp_path, expires_at=(now + timedelta(hours=2)).isoformat())
    first = "2026-12-01T23:35:59.460464+00:00"
    synced = now.isoformat() if resume else saved
    x.data = {"chat": {"synced_at": synced, "first_sync_start": first}}
    if resume:
        x.data["chat"]["sweep"] = {"at": now.isoformat(), "start": saved, "queue": [],
                                   "listed": False, "list_token": "saved-page"}
    result = poll(x, max_cost=0)
    assert result.reached_cursor and not result.events
    assert query(transport, 1)["unread_only"] == ["true"]
    assert "start_time" not in query(transport, 1)
    assert x.data["chat"]["synced_at"] == now.isoformat() and "sweep" not in x.data["chat"]
    assert x.data["chat"]["first_sync_start"] == first
    if resume:
        assert query(transport, 1)["pagination_token"] == ["saved-page"]
    assert len(transport.calls) == 2 and not transport.responses


def test_requests_decrypt_in_list_and_keep_request_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message()})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True), response({"data": [{
        **message_request(), "conversation_key_events": ["request-key"]}]}), response({"data": []})], fake)
    result = poll(x)
    assert result.events[0].text.startswith("[message request] ")
    assert result.events[0].raw["message_request"] is True and result.events[0].raw["request_id"] == "1000003"
    assert result.events[0].raw["request_inbox"] == "you_may_know"
    assert result.cost_usd == 0
    assert result.events[0].conversation_id == CONVERSATION
    assert x.data["chat"]["requests"] == {CONVERSATION: "1000003"}
    assert query(transport, 2) == {"inbox_type": ["you_may_know"], "max_results": ["50"]}
    assert ("decrypt", ["encoded-3000001", "request-key"]) in fake.calls
    assert all("/message_requests/1000003" not in call[1] for call in transport.calls)


def test_request_with_encoded_create_without_request_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto({"request-create": message()})
    request = message_request(message_events=[], encoded_message_create_event="request-create",
                              conversation_key_events=["request-key"])
    x, _, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True), response({"data": [request]}),
        response({"data": []}), conversations(has_message_requests=True), response({"data": [request]}), response({"data": []})], fake)
    assert len(poll(x).events) == 1
    assert not poll(x).events


def test_saved_first_sync_start_keeps_microsecond_request_boundary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = (NOW - timedelta(hours=24)).replace(microsecond=460464)
    before = first - timedelta(microseconds=1)
    fake = FakeChatCrypto({"encoded-3000002": message("3000002", created_at=first.isoformat()),
                           "encoded-3000001": message(created_at=before.isoformat())})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(has_message_requests=True),
        response({"data": [message_request(message_events=["encoded-3000002", "encoded-3000001"])]}),
        response({"data": []})], fake)
    x.data = {"chat": {"first_sync_start": first.isoformat()}}
    result = poll(x)
    assert result.reached_cursor and [item.event_id for item in result.events] == ["3000002"]
    assert x.data["chat"]["first_sync_start"] == first.isoformat()
    assert len(transport.calls) == 4 and not transport.responses


def test_own_version_change_pauses_chat_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    x, transport, _ = platform(tmp_path, monkeypatch, [public("2")])
    assert poll(x).events == () and poll(x).events == ()
    assert not x.conversation_tools() and x.public_tools() and len(transport.calls) == 1
    assert caplog.text.count("action=x_chat_keys_stale") == 1


def test_pending_checkpoint_precedes_send_and_retry_reuses_payload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), TransportError("timeout"),
        response({"data": {"encoded_message_event": "server-event"}}, 201)])
    checkpoints: list[Json] = []
    x.media_checkpoint = lambda: checkpoints.append(deepcopy(x.data))
    with pytest.raises(Exception) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.writes and caught.value.cost_usd == 0.015
    pending = next(iter(checkpoints[0]["chat"]["pending"].values()))
    assert pending["payload"]["message_id"] == "fake-message-1"
    result = x.execute(send(), SCOPE)
    assert result.data == {"message_id": "fake-message-1"} and result.cost_usd == 0.015
    assert transport.body(1) == transport.body(2)
    assert set(transport.body(1)) == {"message_id", "encoded_message_create_event", "encoded_message_event_signature", "xdk_version"}
    assert fake.counter == 1 and not x.data["chat"]["pending"]
    assert urlsplit(transport.calls[1][1]).path == f"/2/chat/conversations/{API_CONVERSATION}/messages"
    assert next(value[0] for name, value in fake.calls if name == "encrypt_text") == CONVERSATION


def test_text_limit_before_reservation_and_attempt(runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [])
    run = runtime(adapter=x)
    spec = x.conversation_tools()[0]
    result = run.engine.sessions._platform(send("界" * 3667), SCOPE, x, spec, [], NOW, Limits())
    assert result.error and "11000" in result.data
    assert not run.store.data["attempts"] and not run.engine.budget.current(NOW)["reservations"] and not transport.calls
    assert x.execute(send("a" * 11001), SCOPE).error


def test_request_accepts_once_and_missing_key_creates_conversation_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state")] * 3)
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), public(), response({}),
        response({"data": [encrypted()], "meta": {"conversation_key_events": ["key-change"]}}),
        response({"data": [], "meta": {"conversation_key_events": ["fallback-key-change"]}}),
        response({"data": {"conversation_id": API_CONVERSATION}}),
        response({"data": {"message_id": "fake-message-1"}}), response({"data": {"message_id": "fake-message-2"}})], fake)
    x.data = {"chat": {"requests": {CONVERSATION: "4000001"}}}
    result = x.execute(send(), SCOPE)
    x.execute(send("again"), SCOPE)
    assert sum("/accept" in call[1] for call in transport.calls) == 1
    assert transport.calls[3][1].startswith(f"https://x.example.invalid/2/chat/conversations/{API_CONVERSATION}/events?")
    assert [query(transport, index)["max_results"] for index in (3, 4)] == [["1"], ["10"]]
    assert transport.calls[5][1].endswith("/2/chat/conversations/1000003/keys")
    assert set(transport.body(5)) == {"conversation_key_version", "conversation_participant_keys", "action_signatures"}
    assert result.cost_usd == pytest.approx(0.025)
    assert [name for name, _ in fake.calls if name in {"encrypt_text", "decrypt", "key_change"}] == [
        "encrypt_text", "decrypt", "encrypt_text", "decrypt", "encrypt_text", "key_change", "encrypt_text", "encrypt_text"]
    assert ("decrypt", ["encoded-3000001", "key-change"]) in fake.calls
    assert all(value[0] == CONVERSATION for name, value in fake.calls if name == "encrypt_text")
    assert ("key_change", CONVERSATION) in fake.calls
    assert ("decrypt", ["fallback-key-change"]) in fake.calls
    assert not query(transport, 1)
    assert transport.calls[2][1].endswith("/message_requests/1000003/accept")
    assert not x.chat.data["requests"]


@pytest.mark.parametrize("code", ["recipient-xchat-setup-required", "recipient-not-messageable", "message-request-not-supported", "ContentsTooLarge"])
def test_chat_refusals_return_original_without_retry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"detail": code}, 400)])
    with pytest.raises(Exception) as caught:
        x.execute(send(), SCOPE)
    assert code in caught.value.says and caught.value.cost_usd == 0 and len(transport.calls) == 2


@pytest.mark.parametrize("code", ["conversation-key-out-of-date", "recipient-key-changed"])
def test_key_errors_refresh_keys_reencrypt_and_retry_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), response({"detail": code}, 400), public(), public(),
        response({}), response({"detail": code}, 400)])
    with pytest.raises(Exception):
        x.execute(send(), SCOPE)
    assert fake.counter == 2 and len(transport.calls) == 6
    assert transport.body(1)["message_id"] != transport.body(5)["message_id"]


@pytest.mark.parametrize("found", [True, False, None])
def test_reconcile_matches_pending_message_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: bool | None) -> None:
    fake = FakeChatCrypto({"encoded-3000001": message(id="fake-message-1" if found else "other-message", sender_id="1000002")})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), TransportError("timeout"), response({"data": [encrypted()]})], fake)
    if found is not None:
        with pytest.raises(Exception):
            x.execute(send(), SCOPE)
    result = x.reconcile({"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": "x_dm_reply", "arguments": send().arguments}}}}, NOW)
    assert result.status == ("sent" if found else "not_sent")
    assert len(transport.calls) == (3 if found is not None else 0)
    if found is not None:
        assert urlsplit(transport.calls[-1][1]).path == f"/2/chat/conversations/{API_CONVERSATION}/events"
        assert next(iter(x.data["chat"]["pending"].values()), {"conversation_id": CONVERSATION})["conversation_id"] == CONVERSATION


def test_encrypted_upload_dimensions_chunks_and_payload_binding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = PNG + b"a" * CHUNK_SIZE
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), response({"data": {
        "session_id": "session-1", "media_hash_key": "fake-hash", "conversation_id": API_CONVERSATION}}),
        response({}), response({}), response({"data": {"success": True}}),
        response({"data": {"encoded_message_event": "server-event"}}, 201)])
    x.media_source = lambda identity: (data, "image/png")
    checkpoints: list[Json] = []
    x.media_checkpoint = lambda: checkpoints.append(deepcopy(x.data))
    result = x.execute(send(images=["d0001"]), SCOPE)
    assert result.cost_usd == 0.03
    assert urlsplit(transport.calls[1][1]).path == "/2/chat/media/upload/initialize"
    assert transport.body(1) == {"conversation_id": CONVERSATION, "total_bytes": len(data) + len(b"encrypted-prefix")}
    pending = next(iter(checkpoints[0]["chat"]["pending"].values()))
    assert pending["conversation_id"] == CONVERSATION
    assert pending["uploads"] == [{"session_id": "session-1", "media_hash_key": "fake-hash"}]
    attachment = next(value[2][0] for name, value in fake.calls if name == "encrypt_text")
    assert attachment == {"attachment_type": "media", "media_hash_key": "fake-hash", "width": 1, "height": 1,
                           "filesize_bytes": len(data), "filename": "image.png"}
    assert ("encrypt_file", (data, "fake-event-1", "fake-hash")) in fake.calls
    for index in range(2):
        body = transport.calls[index + 2][3]
        assert urlsplit(transport.calls[index + 2][1]).path == "/2/chat/media/upload/session-1/append"
        assert b'name="conversation_id"\r\n\r\n1000002:1000003' in body
        assert b'name="media_hash_key"\r\n\r\nfake-hash' in body
        assert f'name="segment_index"\r\n\r\n{index}'.encode() in body
        chunk = body.split(b"Content-Type: application/octet-stream\r\n\r\n", 1)[1].rsplit(b"\r\n--", 1)[0]
        assert len(chunk) <= 3 * 1024 * 1024
    assert transport.calls[4][1].endswith("/2/chat/media/upload/session-1/finalize") and "media" not in x.data
    assert transport.body(4) == {"conversation_id": CONVERSATION, "media_hash_key": "fake-hash",
                                 "num_parts": "2", "message_id": "fake-message-1"}
    assert urlsplit(transport.calls[5][1]).path == f"/2/chat/conversations/{API_CONVERSATION}/messages"


def test_second_finalize_failure_bills_one_image(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"data": {"media_hash_key": "first", "session_id": "session-1"}}),
        response({"data": {"media_hash_key": "second", "session_id": "session-2"}}), response({}),
        response({"data": {"success": True}}), response({}), response({"detail": "second refused"}, 400)])
    x.media_source = lambda identity: (PNG, "image/png")
    with pytest.raises(Exception) as caught:
        x.execute(send(images=["d0001", "d0002"]), SCOPE)
    assert caught.value.cost_usd == 0.015 and not caught.value.writes and len(transport.calls) == 7


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("reply_first", [True, False])
def test_session_marks_read_once_even_without_reply(runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                  dry_run: bool, reply_first: bool) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"data": {"message_id": "fake-message-1"}}), response({})]
                              if reply_first else [response({})])
    run = runtime(adapter=x, dry_run=dry_run)
    run.store.data["adapter_data"]["x"] = x.data
    script = [reply("x_dm_reply", text="reply"), ChatResult()] if reply_first else [ChatResult()]
    run.provider.script.extend(script)
    result = run.engine.sessions.run(SCOPE, "system", "user", [], NOW, Limits(), [])
    assert result.completed
    assert sum(call[1].endswith("/read") for call in transport.calls) == (0 if dry_run else 1)
    if not dry_run:
        assert transport.body() == {}
        assert transport.calls[-1][2]["Content-Type"] == "application/json"
        assert urlsplit(transport.calls[-1][1]).path == f"/2/chat/conversations/{API_CONVERSATION}/read"


def test_mark_read_failure_only_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    x, _, _ = platform(tmp_path, monkeypatch, [response({}, 403)])
    x.conversation_done(SCOPE)
    assert "action=x_chat_mark_read_failed" in caplog.text


def unlock_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, public_records: list[Json] | None = None) -> tuple[object, list[tuple[object, ...]], bytearray]:
    data = sample()
    data["adapters"]["x"] = settings(**ENV)
    config = load_config(save(tmp_path, data))
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    record = {"public_key_version": "1", "juicebox_config": {"max_guess_count": 5}}
    monkeypatch.setattr(cli.XClient, "request", lambda *args, **kwargs: {"data": [record] if public_records is None else public_records})
    calls: list[tuple[object, ...]] = []
    keys = bytearray(b"k" * 64)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "fictional-pin")
    def unlock(*args: object) -> bytearray:
        calls.append(args)
        return keys
    monkeypatch.setattr(cli, "unlock_keys", unlock)
    return config, calls, keys


def test_unlock_terminal_atomic_write_and_no_secret_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    config, calls, keys = unlock_fixture(tmp_path, monkeypatch)
    requests: list[tuple[str, str, Json]] = []
    original_request = cli.XClient.request
    def request(client: object, method: str, path: str, **kwargs: object) -> Json:
        requests.append((method, path, kwargs))
        return original_request(client, method, path, **kwargs)
    monkeypatch.setattr(cli.XClient, "request", request)
    path = tmp_path / "secrets.env"
    encoded = base64.b64encode(keys).decode()
    replacements = []
    import vessel.core.state as state
    original_replace = state.os.replace
    def capture_replace(source: object, target: object) -> None:
        replacements.append((source, target))
        original_replace(source, target)
    monkeypatch.setattr(state.os, "replace", capture_replace)
    assert cli.x_chat_command(config, tmp_path, path) == 0
    assert path.read_text(encoding="utf-8") == f"VESSEL_X_CHAT_KEYS={encoded}\nVESSEL_X_CHAT_KEY_VERSION=1\n"
    assert len(replacements) == 1 and replacements[0][1] == path and not any(keys)
    assert calls[0][1:] == ("fictional-pin", "1000002", "1")
    out = capsys.readouterr().out
    assert "max_guess_count=5" in out and encoded not in out and "fictional-pin" not in out
    assert requests == [("GET", "/2/users/1000002/public_keys", {})]


def test_unlock_non_terminal_and_existing_assignments_refuse_before_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, calls, _ = unlock_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    path = tmp_path / "secrets.env"
    assert cli.x_chat_command(config, tmp_path, path) == 1 and not calls and not path.exists()
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    path.write_text("OTHER=value\nVESSEL_X_CHAT_KEY_VERSION=2\n", encoding="utf-8")
    assert cli.x_chat_command(config, tmp_path, path) == 1 and not calls
    assert cli.x_chat_command(config, tmp_path, path, force=True) == 0
    assert path.read_text(encoding="utf-8").count("VESSEL_X_CHAT_KEY_VERSION=") == 1
    assert path.read_text(encoding="utf-8").startswith("OTHER=value\n")


@pytest.mark.parametrize("remaining", [3, None])
def test_wrong_pin_stops_after_one_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                         capsys: pytest.CaptureFixture[str], remaining: int | None) -> None:
    config, calls, _ = unlock_fixture(tmp_path, monkeypatch)
    def wrong(*args: object) -> bytearray:
        calls.append(args)
        raise ChatCryptoError("InvalidPin", remaining)
    monkeypatch.setattr(cli, "unlock_keys", wrong)
    path = tmp_path / "secrets.env"
    assert cli.x_chat_command(config, tmp_path, path) == 1 and len(calls) == 1 and not path.exists()
    out = capsys.readouterr().out
    assert ("Wrong PIN; 3 attempts left" if remaining is not None else "Wrong PIN; attempts left unknown") in out
    assert "fictional-pin" not in out


def test_unlock_without_registered_keys_never_asks_for_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                        capsys: pytest.CaptureFixture[str]) -> None:
    config, calls, _ = unlock_fixture(tmp_path, monkeypatch, [])
    assert cli.x_chat_command(config, tmp_path, tmp_path / "secrets.env") == 1 and not calls
    assert "X Chat is not set up for this account" in capsys.readouterr().out


def test_no_legacy_dm_endpoints_in_adapter_and_version_is_packaged() -> None:
    for relative in ("vessel/adapters/x/adapter.py", "vessel/adapters/x/chat.py"):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "/2/dm_events" not in source and "/2/dm_conversations/" not in source and "dm_billed" not in source
    assert 'version = "0.19.0"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'chatxdk==0.8.2' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "## 0.8.0" in (ROOT / "UPDATES.md").read_text(encoding="utf-8")


def test_hotfix_update_precedes_preserved_chat_update() -> None:
    updates = (ROOT / "UPDATES.md").read_text(encoding="utf-8")
    hotfix = ("Since 0.8.0, checks for mentions and private messages were failing with an X error about start_time; "
              "that is fixed, and anything missed should arrive now.")
    assert updates.split("## 0.8.1\n\n", 1)[1].split("## ", 1)[0] == hotfix + "\n\n"
    previous = updates.split("## 0.8.0\n\n", 1)[1].split("\n## ", 1)[0]
    assert "Private messages now work: X moved direct messages to encrypted X Chat" in previous
    assert "Strangers' first messages arrive as message requests" in previous
    assert "Conversations you have handled are marked as read." in previous
    assert "Images people send you in private show as `[image]` for now." in previous


def test_dimensions_and_unknown_headers() -> None:
    assert dimensions(PNG) == (1, 1)
    assert dimensions(b"unknown") == (0, 0)
    jpeg = b"\xff\xd8\xff\xc0\0\x0b\x08\0\x02\0\x03\x01\x01\x11\0"
    assert dimensions(jpeg) == (3, 2)
    webp = b"RIFF\0\0\0\0WEBPVP8X\x0a\0\0\0\0\0\0\0\x02\0\0\x03\0\0"
    assert dimensions(webp) == (3, 4)


def test_sdk_normalization_maps_original_indexes_and_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    class SDKError(ValueError):
        kind = "DecryptionError"
    sdk = SimpleNamespace(ChatXdkError=SDKError, DecryptEventsParams=lambda events: events)
    monkeypatch.setattr(crypto_module, "_sdk", lambda: sdk)
    body = {"type": "Message", "id": "fake-message", "sequence_id": "3000001", "sender_id": "1000003",
            "conversation_id": CONVERSATION, "created_at_msec": int(NOW.timestamp() * 1000), "verified": True,
            "conversation_key_version": "1",
            "content": {"content_type": "Text", "text": "hello", "attachments": [{"media": {
                "type": "IMAGE", "media_hash_key": "hash", "dimensions": {"width": 2, "height": 3}, "filename": "a.png"}}]}}
    raw = {"events": [{"original_b64": "first", "event": body},
                      {"original_b64": "key", "event": {"type": "ConversationKeyChange"}},
                      {"original_b64": "unverified", "event": {**body, "verified": False}}],
           "errors": {"1": "private-sdk-error-text"}, "missing_signing_keys": {"1": ["1000003"]}}
    crypto = XdkChatCrypto()
    crypto.chat = SimpleNamespace(decrypt_events=lambda events: raw, missing_public_keys=lambda result: ["1000003"])
    result = crypto.decrypt(["first", "broken", "key", "unverified"])
    assert [entry["index"] for entry in result.items] == [0, 1, 2, 3]
    assert result.items[0]["message"]["created_at"] == NOW.isoformat()
    assert result.items[0]["message"]["images"] == [{"media_hash_key": "hash", "width": 2, "height": 3, "filename": "a.png"}]
    assert result.items[1]["message"] is None and result.items[1]["error"]
    assert result.items[2] == {"index": 2, "message": None, "error": None}
    assert result.items[3]["error"] == "unverified_message"
    assert crypto.missing_users(result) == ["1000003"]


def test_crypto_unlock_uses_params_and_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []
    class SDKError(ValueError):
        kind = "InvalidPin"
        guesses_remaining = 2
    class Chat:
        def __init__(self, config_json: str) -> None:
            calls.append(("create", config_json))
        def unlock(self, pin: str) -> None:
            calls.append(("unlock", pin))
            raise SDKError("must not be exposed")
    monkeypatch.setattr(crypto_module, "_sdk", lambda: SimpleNamespace(Chat=Chat, ChatXdkError=SDKError))
    with pytest.raises(ChatCryptoError) as caught:
        crypto_module.unlock_keys("{}", "fictional-pin", "1000002", "1")
    assert caught.value.kind == "InvalidPin" and caught.value.guesses_remaining == 2
    assert calls == [("create", "{}"), ("unlock", "fictional-pin")]


def test_core_checkpoints_ciphertext_in_attempt_before_http(runtime: RuntimeFactory, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), TransportError("timeout")])
    run = runtime(adapter=x)
    run.provider.script.append(reply("x_dm_reply", text="reply"))
    run.engine.sessions.run(SCOPE, "system", "user", [], NOW, Limits(), [])
    saved = StateStore(run.data_dir).data
    attempt = next(iter(saved["attempts"].values()))
    pending = attempt["record"]["payload"]["chat"]
    assert pending["payload"]["message_id"] == "fake-message-1" and pending["ready"]
    assert saved["adapter_data"]["x"]["chat"]["pending"]
    assert len(transport.calls) == 2


def test_only_dms_keeps_unfinished_mentions_and_lists_unread(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations()])
    start = (NOW - timedelta(minutes=10)).isoformat()
    x.data = {"chat": {"synced_at": start}}
    unfinished = {"latest": "2000002", "next_token": "mention2", "done": False}
    result = poll(x, progress={"mentions": deepcopy(unfinished)}, cursor=json.dumps({"mentions": "2000001", "dm": "9999999"}))
    assert result.reached_cursor and result.progress == {"mentions": unfinished}
    assert query(transport, 1)["unread_only"] == ["true"]
    assert "start_time" not in query(transport, 1)
    assert x.data["chat"]["synced_at"] == NOW.isoformat()
    assert json.loads(result.cursor)["mentions"] == "2000001"


@pytest.mark.parametrize("flag", [None, False])
def test_request_list_is_not_queried_without_positive_conversation_list_flag(tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch, flag: bool | None) -> None:
    meta = {} if flag is None else {"has_message_requests": flag}
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(**meta)])
    assert poll(x, max_cost=0).reached_cursor
    assert len(transport.calls) == 2 and x.data["chat"]["synced_at"] == NOW.isoformat()


@pytest.mark.parametrize("failure,status", [(response({"detail": "private-response-body"}, 503), "503"),
    (response({"data": None}), "200"), (HttpResponse(200, {}, b"not-json"), "200"),
    (TransportError("private-network-error"), "None")])
def test_request_list_failure_preserves_conversation_results_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                         caplog: pytest.LogCaptureFixture,
                                                                         failure: HttpResponse | Exception, status: str) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000001": message()})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), conversations(conversation(), has_message_requests=True),
        failure, response({"data": []})], fake)
    result = poll(x, max_cost=0.02)
    assert result.reached_cursor and not result.events
    assert result.cost_usd == 0 and x.data["chat"]["conversations"] == {}
    assert x.data["chat"]["synced_at"] == NOW.isoformat() and "sweep" not in x.data["chat"]
    assert len(transport.calls) == 4 and f"action=x_chat_requests_failed status={status}" in caplog.text
    assert query(transport, 3)["inbox_type"] == ["low_quality"]
    assert "private-response-body" not in caplog.text and "private-network-error" not in caplog.text


def test_request_pages_use_only_tokens_skip_unknown_records_and_cost_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                       caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    fake = FakeChatCrypto({"encoded-3000001": message()})
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        conversations(has_message_requests=True, has_more=True, next_token="list-2"), conversations(),
        response({"data": [message_request(message_events=[], encoded_message_create_event=None, text="private-unknown-text")],
                  "meta": {"next_token": "request-2"}}),
        response({"data": [message_request()]}), response({"data": []})], fake)
    result = poll(x, max_cost=0)
    assert result.reached_cursor and len(result.events) == 1 and result.cost_usd == 0
    assert query(transport, 3) == {"inbox_type": ["you_may_know"], "max_results": ["50"]}
    assert query(transport, 4) == {"inbox_type": ["you_may_know"], "max_results": ["50"], "pagination_token": ["request-2"]}
    assert f"action=x_chat_request_skipped conversation={CONVERSATION}" in caplog.text
    assert "private-unknown-text" not in caplog.text and "x_chat_requests_failed" not in caplog.text


def test_invalid_state_recovers_cached_key_from_latest_page_without_creating_key(tmp_path: Path,
                                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state"), None])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"data": [encrypted()],
        "meta": {"conversation_key_events": ["server-key-event"]}}),
        response({"data": {"encoded_message_event": "server-event"}}, 201)], fake)
    result = x.execute(send(), SCOPE)
    assert result.data == {"message_id": "fake-message-1"} and result.cost_usd == pytest.approx(0.025)
    assert [name for name, _ in fake.calls if name in {"encrypt_text", "decrypt", "key_change"}] == [
        "encrypt_text", "decrypt", "encrypt_text"]
    assert ("decrypt", ["encoded-3000001", "server-key-event"]) in fake.calls
    assert len(transport.calls) == 3 and query(transport, 1)["max_results"] == ["1"]


@pytest.mark.parametrize("kind", ["invalid_input", "parse", "decryption", "verification", "invalid_pin", "juicebox"])
def test_other_encrypt_errors_do_not_load_page_or_create_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError(kind)])
    x, transport, _ = platform(tmp_path, monkeypatch, [public()], fake)
    with pytest.raises(Exception) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.cost_usd == 0 and not caught.value.writes and len(transport.calls) == 1
    assert not any(name in {"key_change", "decrypt"} for name, _ in fake.calls)


@pytest.mark.parametrize("failure,expected", [(response({}, 403), 0), (TransportError("timeout"), 0.01),
    (response({"data": [encrypted()], "errors": [{"detail": "partial"}]}), 0.01),
    (response({"data": None}), 0.01)])
def test_key_recovery_page_failure_charges_read_and_never_sends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              failure: HttpResponse | Exception, expected: float) -> None:
    fake = FakeChatCrypto(encrypt_errors=[ChatCryptoError("invalid_state")])
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), failure], fake)
    with pytest.raises(Exception) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.cost_usd == expected and not caught.value.writes and len(transport.calls) == 2
    assert not any(name == "key_change" for name, _ in fake.calls)


@pytest.mark.parametrize("body", [{"encoded_message_event": "server-event"}, {}])
def test_created_message_uses_pending_id_without_response_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Json) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(), response({"data": body}, 201)])
    result = x.execute(send(), SCOPE)
    assert result.data == {"message_id": "fake-message-1"} and not x.data["chat"]["pending"]
    assert len(transport.calls) == 2 and result.cost_usd == 0.015


@pytest.mark.parametrize("body", [{}, {"data": None}, {"data": []}])
def test_non_object_send_response_keeps_pending_for_reconciliation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Json) -> None:
    x, _, _ = platform(tmp_path, monkeypatch, [public(), response(body, 201)])
    with pytest.raises(Exception) as caught:
        x.execute(send(), SCOPE)
    assert caught.value.writes and caught.value.unparsable and caught.value.cost_usd == 0.015
    assert next(iter(x.data["chat"]["pending"].values()))["payload"]["message_id"] == "fake-message-1"


@pytest.mark.parametrize("body", [{"data": {"success": False}}, {"data": {}}, {}, {"data": None}, {"data": {"success": "true"}}])
def test_finalize_requires_true_success_before_sending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Json) -> None:
    x, transport, _ = platform(tmp_path, monkeypatch, [public(),
        response({"data": {"session_id": "session-1", "media_hash_key": "fake-hash"}}), response({}), response(body)])
    x.media_source = lambda identity: (PNG, "image/png")
    with pytest.raises(Exception) as caught:
        x.execute(send(images=["d0001"]), SCOPE)
    assert caught.value.cost_usd == 0 and not caught.value.writes and len(transport.calls) == 4
    assert transport.body(3)["num_parts"] == "1" and transport.body(3)["message_id"] == "fake-message-1"
    pending = next(iter(x.data["chat"]["pending"].values()))
    assert pending["uploaded"] == 0 and not pending.get("ready")


@pytest.mark.parametrize("body", [{"media_hash_key": "fake-hash"}, {"session_id": "session-1"}])
def test_upload_initialization_requires_hash_and_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: Json) -> None:
    x, transport, fake = platform(tmp_path, monkeypatch, [public(), response({"data": body})])
    x.media_source = lambda identity: (PNG, "image/png")
    with pytest.raises(Exception) as caught:
        x.execute(send(images=["d0001"]), SCOPE)
    assert caught.value.unparsable and caught.value.cost_usd == 0 and len(transport.calls) == 2
    assert not any(name == "encrypt_text" for name, _ in fake.calls)


def test_public_key_query_passes_full_records_to_sdk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {"public_key_version": "1", "public_key": "fake-public-key", "user_id": "1000002",
              "connected_apps": [{"app_id": "fictional-app"}], "juicebox_config": {"max_guess_count": 5}}
    x, transport, fake = platform(tmp_path, monkeypatch, [response({"data": [record]}), conversations()])
    assert poll(x).reached_cursor
    assert not query(transport, 0)
    assert ("add_public_keys", {"1000002": [record]}) in fake.calls


def test_decryption_error_does_not_invent_identity_version_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    x, _, fake = platform(tmp_path, monkeypatch, [public()])
    assert x.chat.ready()
    def failed(encoded: list[str]) -> None:
        raise ChatCryptoError("decryption")
    monkeypatch.setattr(fake, "decrypt", failed)
    assert x.chat.decrypt(["encoded-event"]) == [{"index": 0, "message": None, "error": "decrypt_failed"}]
    assert not x.chat.stale and x.conversation_tools()
