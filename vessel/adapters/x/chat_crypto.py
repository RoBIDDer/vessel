"""Lazy Chat XDK boundary; no SDK objects or private keys enter persisted state."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from vessel.types import Json


@dataclass
class DecryptResult:
    items: list[Json]
    raw: Json


class ChatCryptoError(ValueError):
    def __init__(self, kind: str, guesses_remaining: int | None = None) -> None:
        self.kind = kind
        self.guesses_remaining = guesses_remaining
        super().__init__(kind)


def _sdk() -> Any:
    import chat_xdk

    return chat_xdk


def _call(operation: Any, *args: Any, **kwargs: Any) -> Any:
    sdk = _sdk()
    try:
        return operation(*args, **kwargs)
    except sdk.ChatXdkError as error:
        raise ChatCryptoError(str(error.kind), getattr(error, "guesses_remaining", None)) from None


def unlock_keys(config_json: str, pin: str, user_id: str, version: str) -> bytearray:
    sdk = _sdk()
    chat = _call(sdk.Chat, config_json)
    _call(chat.unlock, pin)
    _call(chat.set_identity, _call(sdk.SetIdentityParams, user_id, version))
    return _call(chat.export_keys)


class XdkChatCrypto:
    def __init__(self) -> None:
        self.chat: Any = None

    def load(self, keys_b64: str, version: str, user_id: str) -> None:
        sdk = _sdk()
        try:
            keys = bytearray(base64.b64decode(keys_b64, validate=True))
        except ValueError:
            raise ChatCryptoError("InvalidKeys") from None
        try:
            self.chat = _call(sdk.Chat)
            _call(self.chat.import_keys, _call(sdk.ImportKeysParams, bytes(keys), signing_key_version=version))
            _call(self.chat.set_identity, _call(sdk.SetIdentityParams, user_id, version))
            _call(self.chat.set_cache_keys, True)
            _call(self.chat.set_reject_unverified, True)
        finally:
            keys[:] = b"\0" * len(keys)

    def add_public_keys(self, records: dict[str, list[Json]]) -> None:
        _call(self.chat.add_public_keys, records)

    def decrypt(self, events: list[str]) -> DecryptResult:
        sdk = _sdk()
        raw = _call(self.chat.decrypt_events, _call(sdk.DecryptEventsParams, events))
        items: list[Json] = [{"index": index, "message": None, "error": None} for index in range(len(events))]
        remaining: dict[str, list[int]] = {}
        for index, event in enumerate(events):
            remaining.setdefault(event, []).append(index)
        for decoded in raw.get("events", []):
            indexes = remaining.get(decoded.get("original_b64"), [])
            if not indexes:
                continue
            index = indexes.pop(0)
            event = decoded["event"]
            if event.get("type") != "Message":
                continue
            content = event.get("content", {})
            images = []
            for attachment in content.get("attachments", []):
                media = attachment.get("media", {})
                if media.get("type") != "IMAGE":
                    continue
                size = media.get("dimensions", {})
                images.append({"media_hash_key": media.get("media_hash_key"), "width": size.get("width", 0),
                               "height": size.get("height", 0), "filename": media.get("filename", "")})
            try:
                created_at = datetime.fromtimestamp(int(event.get("created_at_msec")) / 1000, timezone.utc).isoformat()
            except (TypeError, ValueError, OverflowError, OSError):
                created_at = None
            items[index]["message"] = {
                **{key: event.get(key) for key in ("id", "sequence_id", "sender_id", "conversation_id", "verified", "conversation_key_version")},
                "created_at": created_at,
                "text": content.get("text", ""), "images": images,
            }
        for field in ("errors", "unverified_key_changes", "undecryptable_key_changes", "rejected_signing_keys", "missing_signing_keys"):
            for index in raw.get(field, {}):
                if str(index).isdigit() and int(index) < len(items):
                    items[int(index)]["error"] = field
        for item in items:
            message = item["message"]
            if message is not None and message.get("verified") is False and message.get("conversation_key_version") is None:
                message["plain"] = True
                message["images"] = []
            elif message is not None and message.get("verified") is not True:
                item["error"] = "unverified_message"
        return DecryptResult(items, raw)

    def missing_users(self, result: DecryptResult) -> list[str]:
        return _call(self.chat.missing_public_keys, result.raw)

    def encrypt_text(self, conversation_id: str, text: str, attachments: list[Json]) -> Json:
        sdk = _sdk()
        payload = _call(self.chat.encrypt_message, _call(sdk.EncryptMessageParams, conversation_id, text, attachments=attachments))
        return {key: getattr(payload, key) for key in ("message_id", "event_b64", "encoded_message_create_event",
                                                      "encoded_message_event_signature", "xdk_version", "conversation_key_version")}

    def encrypt_file(self, data: bytes, event_b64: str, media_hash_key: str) -> bytes:
        sdk = _sdk()
        return _call(self.chat.encrypt_file, _call(sdk.EncryptFileParams, data, event_b64, media_hash_key))

    def encrypted_size(self, n: int) -> int:
        return _call(_sdk().encrypted_file_size, n)

    def decrypt_file(self, data: bytes, event_b64: str, keys: dict[str, bytes] | None,
                     media_hash_key: str) -> bytes:
        sdk = _sdk()
        return _call(self.chat.decrypt_file, _call(sdk.DecryptFileParams, data, event_b64, keys,
                                                 media_hash_key=media_hash_key))

    def key_change(self, conversation_id: str) -> Json:
        sdk = _sdk()
        return _call(self.chat.prepare_conversation_key_change, _call(sdk.ConversationKeyChangeParams, conversation_id=conversation_id))
