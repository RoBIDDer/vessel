"""Configurable X Chat crypto with deterministic payloads and complete call capture."""

from __future__ import annotations

from collections import deque
from copy import deepcopy

from vessel.adapters.x.chat_crypto import ChatCryptoError, DecryptResult
from vessel.types import Json


class FakeChatCrypto:
    def __init__(self, messages: dict[str, Json | None | Exception] | None = None, *, missing: list[list[str]] | None = None,
                 encrypt_errors: list[Exception | None] | None = None) -> None:
        self.messages = messages or {}
        self.missing = deque(missing or [])
        self.encrypt_errors = deque(encrypt_errors or [])
        self.calls: list[tuple[str, object]] = []
        self.counter = 0
        self.conversation_keys: dict[str, dict[str, bytes]] = {}
        self.media_result: bytes | Exception = b"\x89PNG\r\n\x1a\nfictional-media"

    def load(self, keys_b64: str, version: str, user_id: str) -> None:
        self.calls.append(("load", (keys_b64, version, user_id)))

    def add_public_keys(self, records: dict[str, list[Json]]) -> None:
        self.calls.append(("add_public_keys", deepcopy(records)))

    def decrypt(self, events: list[str]) -> DecryptResult:
        self.calls.append(("decrypt", list(events)))
        items = []
        for index, event in enumerate(events):
            message = self.messages.get(event)
            items.append({"index": index, "message": None if isinstance(message, Exception) else deepcopy(message),
                          "error": "fake_decryption_failure" if isinstance(message, Exception) else None})
        return DecryptResult(items, {"conversation_keys": {"keys_by_conversation": deepcopy(self.conversation_keys)}})

    def missing_users(self, result: DecryptResult) -> list[str]:
        self.calls.append(("missing_users", deepcopy(result.items)))
        return self.missing.popleft() if self.missing else []

    def encrypt_text(self, conversation_id: str, text: str, attachments: list[Json]) -> Json:
        self.calls.append(("encrypt_text", (conversation_id, text, deepcopy(attachments))))
        if self.encrypt_errors:
            error = self.encrypt_errors.popleft()
            if error is not None:
                raise error
        self.counter += 1
        return {"message_id": f"fake-message-{self.counter}", "event_b64": f"fake-event-{self.counter}",
                "encoded_message_create_event": f"fake-create-{self.counter}",
                "encoded_message_event_signature": f"fake-signature-{self.counter}",
                "xdk_version": "0.7.13", "conversation_key_version": "1"}

    def encrypt_file(self, data: bytes, event_b64: str, media_hash_key: str) -> bytes:
        self.calls.append(("encrypt_file", (data, event_b64, media_hash_key)))
        return b"encrypted-prefix" + data

    def encrypted_size(self, n: int) -> int:
        self.calls.append(("encrypted_size", n))
        return n + len(b"encrypted-prefix")

    def decrypt_file(self, data: bytes, event_b64: str, keys: dict[str, bytes] | None,
                     media_hash_key: str) -> bytes:
        self.calls.append(("decrypt_file", (data, event_b64, deepcopy(keys), media_hash_key)))
        if isinstance(self.media_result, Exception):
            raise self.media_result
        return self.media_result

    def key_change(self, conversation_id: str) -> Json:
        self.calls.append(("key_change", conversation_id))
        return {"conversation_id": conversation_id, "conversation_key": "fake-conversation-key",
                "conversation_key_version": "1", "conversation_participant_keys": [], "action_signatures": []}
