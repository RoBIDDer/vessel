"""Bot API payloads, UTF-16 limits, sanitized errors and image downloads."""

from __future__ import annotations

from datetime import timedelta
from email import policy
from email.parser import BytesParser
import json
from pathlib import Path

import pytest

from tests.conftest import NOW
from tests.fakes.telegram import PERSON, PNG, TOKEN, adapter, ok
from tests.fakes.transport import FakeTransport, response
from vessel.adapters.telegram import TelegramError
from vessel.http import HttpResponse, TransportError
from vessel.images.common import MAX_IMAGE_BYTES
from vessel.types import Scope, ToolCall


def parts(transport: FakeTransport) -> list:
    content_type = transport.calls[-1][2]["Content-Type"]
    encoded = b"Content-Type: " + content_type.encode("ascii") + b"\r\nMIME-Version: 1.0\r\n\r\n" + transport.calls[-1][3]
    return list(BytesParser(policy=policy.default).parsebytes(encoded).iter_parts())


@pytest.mark.parametrize("count,method", [(0, "sendMessage"), (1, "sendPhoto"), (2, "sendMediaGroup"), (10, "sendMediaGroup")])
def test_send_uses_one_request_and_plain_text_with_correct_multipart(tmp_path: Path, count: int, method: str) -> None:
    result = [{"message_id": i + 100} for i in range(count)] if count > 1 else {"message_id": 100}
    transport = FakeTransport([ok(result)])
    platform = adapter(tmp_path, transport, media_source=lambda identity: (PNG, "image/png"))
    call = ToolCall("send", "telegram_dm_reply", {"text": "**plain text** 😀", "images": [f"d{i}" for i in range(count)]})
    sent = platform.execute(call, Scope("dm", "telegram", PERSON, PERSON))
    assert len(transport.calls) == 1 and transport.calls[0][:2] == ("POST", f"https://api.telegram.org/bot{TOKEN}/{method}")
    assert sent.data["message_id"] == ([i + 100 for i in range(count)] if count > 1 else 100)
    assert platform.data["contacts"][PERSON]["last_out"] == NOW.isoformat()
    assert b"parse_mode" not in transport.calls[0][3]
    if count == 0:
        assert transport.body() == {"chat_id": PERSON, "text": "**plain text** 😀"}
    else:
        decoded = parts(transport)
        fields = {item.get_param("name", header="content-disposition"): item for item in decoded}
        assert fields["chat_id"].get_payload(decode=True).decode() == PERSON
        if count == 1:
            assert fields["caption"].get_payload(decode=True).decode() == "**plain text** 😀"
            images = [fields["photo"]]
        else:
            media = json.loads(fields["media"].get_payload(decode=True))
            assert media[0]["caption"] == "**plain text** 😀" and all("caption" not in item for item in media[1:])
            assert [item["media"] for item in media] == [f"attach://photo{i}" for i in range(count)]
            images = [fields[f"photo{i}"] for i in range(count)]
        assert all(item.get_payload(decode=True) == PNG and item.get_content_type() == "image/png" for item in images)


@pytest.mark.parametrize("images,text,valid", [([], "x" * 4096, True), ([], "😀" * 2048, True),
    ([], "😀" * 2048 + "x", False), (["d1"], "😀" * 512, True), (["d1"], "😀" * 512 + "x", False),
    (["d1"] * 11, "", False), (["d1"] * 10, "", True), ([], "", False), ("d1", "hi", False)])
def test_reply_validation_counts_utf16_units_and_images(tmp_path: Path, images: object, text: str, valid: bool) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    error = platform.validate(ToolCall("check", "telegram_dm_reply", {"text": text, "images": images}))
    assert (error is None) == valid
    if not valid:
        assert any(word in error for word in ("4096", "1024", "10", "required", "list"))


def test_missing_image_bytes_refuses_entire_send_without_request(tmp_path: Path) -> None:
    transport = FakeTransport([])

    def image(identity: str) -> tuple[bytes, str]:
        if identity == "d2":
            raise OSError(TOKEN)
        return PNG, "image/png"

    platform = adapter(tmp_path, transport, media_source=image)
    with pytest.raises(TelegramError) as caught:
        platform.execute(ToolCall("send", "telegram_dm_reply", {"text": "hello", "images": ["d1", "d2"]}),
                         Scope("dm", "telegram", PERSON, PERSON))
    assert not transport.calls and caught.value.writes and caught.value.status == 400
    assert TOKEN not in str(caught.value) + caught.value.says


@pytest.mark.parametrize("status,writes,kind,seconds,outcome", [
    (429, True, "target_stop", 17, "not_sent"), (429, False, "global_pause", 17, "not_sent"),
    (403, True, "target_stop", 86400, "not_sent"), (403, False, "none", None, "not_sent"),
    (401, True, "global_pause", 3600, "not_sent"), (404, False, "global_pause", 3600, "not_sent"),
    (409, False, "global_pause", 1800, "not_sent"), (400, True, "none", None, "not_sent"),
    (None, True, "unknown", None, "unknown"), (503, True, "unknown", None, "unknown"),
    (200, True, "unknown", None, "unknown"), (None, False, "unknown", None, "not_sent"),
    (503, False, "unknown", None, "not_sent"), (200, False, "unknown", None, "not_sent"),
])
def test_error_table_and_token_redaction(tmp_path: Path, status: int | None, writes: bool, kind: str,
                                       seconds: int | None, outcome: str) -> None:
    secret_body = f"failed {TOKEN} https://api.telegram.org/bot{TOKEN}/sendMessage"
    failure = (TransportError(secret_body) if status is None else
               HttpResponse(200, {}, secret_body.encode()) if status == 200 else
               response({"ok": False, "error_code": status, "description": secret_body,
                         "parameters": {"retry_after": 17}}, status))
    platform = adapter(tmp_path, FakeTransport([failure]))
    with pytest.raises(TelegramError) as caught:
        platform.client.request("sendMessage" if writes else "getUpdates", writes=writes, target=PERSON if writes else None)
    signal = platform.classify_error(caught.value)
    assert (signal.kind, signal.outcome, signal.status) == (kind, outcome, status)
    assert signal.until == (NOW + timedelta(seconds=seconds) if seconds is not None else None)
    assert signal.target == (PERSON if kind == "target_stop" else None)
    assert TOKEN not in str(caught.value) + caught.value.says + signal.says
    assert "https://api.telegram.org" not in caught.value.says


def test_ok_false_at_http_200_and_default_retry_delay(tmp_path: Path) -> None:
    platform = adapter(tmp_path, FakeTransport([response({"ok": False, "error_code": 429, "description": TOKEN})]))
    with pytest.raises(TelegramError) as caught:
        platform.client.request("getUpdates")
    signal = platform.classify_error(caught.value)
    assert signal.status == 429 and signal.until == NOW + timedelta(seconds=60) and "[redacted]" in signal.says


@pytest.mark.parametrize("result", [{}, {"message_id": TOKEN}, [{"message_id": 1}], None])
def test_malformed_success_after_send_has_unknown_outcome(tmp_path: Path, result: object) -> None:
    platform = adapter(tmp_path, FakeTransport([ok(result)]))
    with pytest.raises(TelegramError) as caught:
        platform.execute(ToolCall("send", "telegram_dm_reply", {"text": "hello"}), Scope("dm", "telegram", PERSON, PERSON))
    signal = platform.classify_error(caught.value)
    assert signal.kind == "unknown" and signal.outcome == "unknown" and TOKEN not in signal.says


@pytest.mark.parametrize("stage", ["lookup", "download", "path", "malformed"])
def test_image_error_paths_never_expose_token_or_file_address(tmp_path: Path, stage: str) -> None:
    responses = ([response({"ok": False, "error_code": 401, "description": TOKEN}, 401)] if stage == "lookup" else
                 [ok({"file_path": "photos/example.png"}), TransportError(f"https://api.telegram.org/file/bot{TOKEN}/example")] if stage == "download" else
                 [ok({"file_path": "https://api.telegram.org/file/bot" + TOKEN + "/example"})] if stage == "path" else
                 [ok({"file_path": TOKEN})])
    platform = adapter(tmp_path, FakeTransport(responses))
    with pytest.raises(TelegramError) as caught:
        platform.fetch_image({"kind": "telegram_photo", "file_id": "example"}, original=False)
    assert TOKEN not in str(caught.value) + caught.value.says


@pytest.mark.parametrize("status,kind,seconds", [(400, "none", None), (401, "none", None),
    (403, "none", None), (404, "none", None), (409, "none", None), (410, "none", None),
    (429, "global_pause", 60), (503, "unknown", None)])
def test_image_download_http_errors_do_not_use_api_authentication_backoff(
        tmp_path: Path, status: int, kind: str, seconds: int | None) -> None:
    transport = FakeTransport([ok({"file_path": "photos/example.png"}),
        HttpResponse(status, {}, f"failed {TOKEN} https://api.telegram.org/file/bot{TOKEN}/example".encode())])
    platform = adapter(tmp_path, transport)
    with pytest.raises(TelegramError) as caught:
        platform.fetch_image({"kind": "telegram_photo", "file_id": "example"}, original=False)
    signal = platform.classify_error(caught.value)
    assert caught.value.download and not caught.value.writes
    assert (signal.kind, signal.status, signal.outcome) == (kind, status, "not_sent")
    assert signal.until == (NOW + timedelta(seconds=seconds) if seconds is not None else None)
    assert signal.target is None and signal.says == "Telegram image download failed"
    assert TOKEN not in str(caught.value) + caught.value.says + signal.says
    assert "https://api.telegram.org" not in signal.says and len(transport.calls) == 2


@pytest.mark.parametrize("status,kind,seconds", [(401, "global_pause", 3600), (403, "none", None),
    (404, "global_pause", 3600), (409, "global_pause", 1800), (429, "global_pause", 60)])
def test_get_file_errors_keep_api_backoff_rules(tmp_path: Path, status: int, kind: str, seconds: int | None) -> None:
    transport = FakeTransport([response({"ok": False, "error_code": status, "description": TOKEN}, status)])
    platform = adapter(tmp_path, transport)
    with pytest.raises(TelegramError) as caught:
        platform.fetch_image({"kind": "telegram_photo", "file_id": "example"}, original=False)
    signal = platform.classify_error(caught.value)
    assert not caught.value.download
    assert (signal.kind, signal.status, signal.outcome) == (kind, status, "not_sent")
    assert signal.until == (NOW + timedelta(seconds=seconds) if seconds is not None else None)
    assert "[redacted]" in signal.says and TOKEN not in signal.says and len(transport.calls) == 1


@pytest.mark.parametrize("size,data,status", [(100, PNG, 200), (MAX_IMAGE_BYTES + 1, PNG, 400),
    (100, b"not an image", 400), (100, b"x" * (MAX_IMAGE_BYTES + 1), 400)])
def test_fetch_image_limits_signature_dimensions_and_private_url(tmp_path: Path, size: int, data: bytes, status: int) -> None:
    transport = FakeTransport([ok({"file_path": "photos/fictional.png", "file_size": size}), HttpResponse(200, {}, data)])
    platform = adapter(tmp_path, transport)
    source = {"kind": "telegram_photo", "conversation_id": PERSON, "event_id": PERSON + ":1", "file_id": "fictional"}
    if status == 200:
        image = platform.fetch_image(source, original=False)
        assert image.url is None and image.mime == "image/png" and (image.width, image.height) == (2, 3)
        assert image.data == PNG and image.cost_usd == 0
        assert transport.calls[1][0:2] == ("GET", f"https://api.telegram.org/file/bot{TOKEN}/photos/fictional.png")
    else:
        with pytest.raises(TelegramError) as caught:
            platform.fetch_image(source, original=True)
        assert caught.value.status == status and TOKEN not in caught.value.says + str(caught.value)
        assert len(transport.calls) == (1 if size > MAX_IMAGE_BYTES else 2)


def test_download_cannot_follow_external_or_traversing_file_paths(tmp_path: Path) -> None:
    transport = FakeTransport([])
    platform = adapter(tmp_path, transport)
    for path in ("https://evil.example.invalid/image", "../image", "/image", "photos//image", "photos/./image"):
        with pytest.raises(TelegramError):
            platform.client.download(path)
    assert not transport.calls
