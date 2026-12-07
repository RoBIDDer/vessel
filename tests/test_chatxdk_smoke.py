"""Local-only interoperability check for the pinned optional native SDK."""

from __future__ import annotations

import base64
from typing import Any

import pytest


def field(value: Any, name: str) -> Any:
    return value[name] if isinstance(value, dict) else getattr(value, name)


def identity(sdk: Any, user_id: str) -> tuple[Any, dict[str, Any]]:
    chat = sdk.Chat()
    chat.set_cache_keys(True)
    generated = chat.generate_keypairs()
    chat.set_identity(sdk.SetIdentityParams(user_id, "1"))
    record = {name: field(generated.public_key, name) for name in
              ("public_key", "signing_public_key", "identity_public_key_signature")}
    record["public_key_version"] = "1"
    return chat, record


def test_chatxdk_text_image_and_export_import_roundtrip() -> None:
    sdk = pytest.importorskip("chat_xdk")
    a, a_public = identity(sdk, "1000001")
    b, b_public = identity(sdk, "1000002")
    public = {"1000001": [a_public], "1000002": [b_public]}
    a.add_public_keys(public)
    b.add_public_keys(public)
    conversation = "1000001:1000002"
    change = a.prepare_conversation_key_change(sdk.ConversationKeyChangeParams(conversation_id=conversation))
    image = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aX1sAAAAASUVORK5CYII=")
    media_hash_key = base64.b64encode(bytes(range(32))).decode("ascii")
    attachment = {"attachment_type": "media", "media_hash_key": media_hash_key, "width": 1, "height": 1,
                  "filesize_bytes": len(image), "filename": "pixel.png"}
    payload = a.encrypt_message(sdk.EncryptMessageParams(conversation, "offline hello", attachments=[attachment]))
    decoded = b.decrypt_event(sdk.DecryptEventParams(payload.event_b64,
        {change["conversation_key_version"]: change["conversation_key"]}))
    event = decoded.get("event", decoded)
    assert event["type"] == "Message" and event["content"]["text"] == "offline hello"
    media = event["content"]["attachments"][0]["media"]
    assert media["media_hash_key"] == media_hash_key and media["dimensions"] == {"width": 1, "height": 1}
    assert media["filename"] == "pixel.png" and media["filesize_bytes"] == len(image)
    encrypted = a.encrypt_file(sdk.EncryptFileParams(image, payload.event_b64, media_hash_key))
    assert len(encrypted) == sdk.encrypted_file_size(len(image))
    assert b.decrypt_file(sdk.DecryptFileParams(encrypted, payload.event_b64,
        {change["conversation_key_version"]: change["conversation_key"]}, media_hash_key=media_hash_key)) == image
    keys = a.export_keys()
    try:
        assert isinstance(keys, bytearray) and len(keys) == 64
        restored = sdk.Chat()
        restored.import_keys(sdk.ImportKeysParams(bytes(keys), signing_key_version="1"))
        restored.set_identity(sdk.SetIdentityParams("1000001", "1"))
        assert restored.matches_registered_key(a_public["public_key"])
    finally:
        keys[:] = b"\0" * len(keys)
