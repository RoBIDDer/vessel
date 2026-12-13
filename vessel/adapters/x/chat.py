"""Encrypted X Chat HTTP workflow, checkpoints and message-ID reconciliation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import re
import secrets
from time import monotonic, sleep
from typing import TYPE_CHECKING, Callable

from vessel.adapters.x.chat_crypto import ChatCryptoError
from vessel.adapters.x.errors import XError
from vessel.adapters.x.time import event_time
from vessel.config import resolve_secret
from vessel.interfaces import ChatCrypto
from vessel.images.common import dimensions
from vessel.types import InboundEvent, Json, ReconcileResult, Scope, ToolCall, ToolResult, aware

if TYPE_CHECKING:
    from vessel.adapters.x.adapter import XAdapter

log = logging.getLogger(__name__)
EVENT_FIELDS = "id,sender_id,created_at,encoded_event,conversation_key_version,message_event_signature"
CHUNK_SIZE = 3 * 1024 * 1024
KEY_RETRY_EVENTS = 10
SEND_FIELDS = ("message_id", "encoded_message_create_event", "encoded_message_event_signature", "xdk_version")


def stamp(value: str) -> datetime:
    return aware(datetime.fromisoformat(value))


def canonical_conversation(identity: str) -> str:
    """Keep SDK, scope and persisted conversation IDs in colon form."""
    return identity.replace("-", ":")


def api_conversation(identity: str) -> str:
    """Use hyphens only in HTTP conversation paths."""
    return identity.replace(":", "-")


def pending_key(conversation_id: str, text: str, images: list[str]) -> str:
    content = json.dumps([canonical_conversation(conversation_id), text, images], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def records(result: Json) -> list[Json]:
    data = result.get("data", [])
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise XError(200, "unparsable response from X Chat", unparsable=True)
    return data


class XChat:
    def __init__(self, owner: XAdapter, crypto: ChatCrypto, *,
                 clock: Callable[[], float] = monotonic, sleeper: Callable[[float], None] = sleep) -> None:
        self.owner = owner
        self.crypto = crypto
        self.loaded = False
        self.stale = False
        self.public_keys: dict[str, list[Json]] = {}
        self.version = ""
        self.conversation_keys: dict[str, dict[str, bytes]] = {}
        self.clock = clock
        self.sleep = sleeper
        self.last_request: float | None = None

    def request_events(self, conversation: str, params: Json) -> Json:
        """Share rate spacing across reads, key recovery and reconciliation."""
        return self.owner.client.request("GET", f"/2/chat/conversations/{api_conversation(conversation)}/events",
                                         params=params, before_attempt=self._wait_for_event_request)

    def _wait_for_event_request(self) -> None:
        """Space actual HTTP attempts, including the client's OAuth retry."""
        if self.last_request is not None:
            remaining = 1.0 - (self.clock() - self.last_request)
            if remaining > 0:
                self.sleep(remaining)
        self.last_request = self.clock()

    def _remember_keys(self, result: Json) -> None:
        for conversation, keys in result.get("conversation_keys", {}).get("keys_by_conversation", {}).items():
            self.conversation_keys.setdefault(canonical_conversation(conversation), {}).update(keys)

    def decrypt_media(self, source: Json, data: bytes) -> bytes:
        try:
            if not self.ready():
                raise ValueError("Chat keys are unavailable")
            keys = self.conversation_keys.get(canonical_conversation(source["conversation_id"]))
            return self.crypto.decrypt_file(data, source["encoded_event"], keys, source["media_hash_key"])
        except Exception:
            log.info("action=x_chat_media_failed")
            raise XError(400, "This image cannot be opened right now", cost_usd=0) from None

    @property
    def data(self) -> Json:
        data = self.owner.data.setdefault("chat", {})
        data.setdefault("conversations", {})
        data.setdefault("pending", {})
        for identity, saved in list(data["conversations"].items()):
            if isinstance(saved, str):
                data["conversations"][identity] = {"top": saved, "segments": []}
        return data

    def read_state(self, conversation: str) -> Json:
        return self.data["conversations"].setdefault(conversation, {"top": None, "segments": []})

    def has_new(self, item: Json) -> bool:
        state = self.data["conversations"].get(item["conversation"], {})
        newest, top = item.get("newest_event_id"), state.get("top")
        if not item.get("unread") or newest is None:
            return False
        return (int(newest) > int(top) if top is not None else
                event_time(newest) >= stamp(self.data["first_sync_start"]))

    def listing(self) -> list[Json]:
        output: list[Json] = []
        for item in self.data.get("listing", []):
            earlier = bool(self.data["conversations"].get(item["conversation"], {}).get("segments"))
            if earlier or self.has_new(item):
                newest = item.get("newest_event_id")
                output.append({**item, "newest_at": event_time(newest).isoformat() if newest else None,
                               "earlier_unread": earlier})
        return deepcopy(output)

    def checkpoint(self) -> None:
        if self.owner.media_checkpoint is not None:
            self.owner.media_checkpoint()

    def _stale(self) -> None:
        if not self.stale:
            log.info("action=x_chat_keys_stale reason=unlock_required")
        self.stale = True

    def ready(self) -> bool:
        if self.stale:
            return False
        if not self.loaded:
            keys = resolve_secret(self.owner.settings["chat_keys_env"])
            self.version = resolve_secret(self.owner.settings["chat_key_version_env"])
            self.owner.auth.secrets.append(keys)
            try:
                self.crypto.load(keys, self.version, self.owner.account_id)
            except ChatCryptoError:
                self._stale()
                return False
            try:
                self.fetch_keys([self.owner.account_id])
            except XError as error:
                error.cost_usd = 0.0
                raise
            except (ValueError, KeyError, TypeError):
                raise XError(200, "unparsable X Chat public keys", unparsable=True, cost_usd=0) from None
            self.loaded = True
        return not self.stale

    def fetch_keys(self, users: list[str], *, refresh: bool = False) -> None:
        for user in dict.fromkeys(users):
            if not re.fullmatch(r"[0-9]+", user):
                continue
            if refresh:
                self.public_keys.pop(user, None)
            if user in self.public_keys:
                continue
            result = self.owner.client.request("GET", f"/2/users/{user}/public_keys")
            keys = records(result)
            if user == self.owner.account_id and (not keys or str(max(keys, key=lambda item: int(item["public_key_version"]))["public_key_version"]) != self.version):
                self._stale()
                return
            if keys:
                self.crypto.add_public_keys({user: keys})
                self.public_keys[user] = keys

    def decrypt(self, encoded: list[str]) -> list[Json]:
        try:
            result = self.crypto.decrypt(encoded)
            self._remember_keys(result.raw)
            missing = self.crypto.missing_users(result)
            if missing:
                self.fetch_keys(missing, refresh=True)
                result = self.crypto.decrypt(encoded)
                self._remember_keys(result.raw)
            return result.items
        except ChatCryptoError:
            return [{"index": index, "message": None, "error": "decrypt_failed"} for index in range(len(encoded))]

    def events(self, conversation: str, items: list[Json], key_events: list[str], request_id: str | None = None, *,
               request_inbox: str = "you_may_know", earlier: bool = False,
               decoded: list[Json] | None = None) -> list[InboundEvent]:
        """Render ordinary reads and predecoded request messages through one path."""
        encoded = [str(item.get("encoded_event", "")) for item in items]
        entries = {entry["index"]: entry for entry in
                   (self.decrypt([*encoded, *key_events]) if decoded is None else decoded)}
        if self.stale:
            return []
        output = []
        for index, item in enumerate(items):
            entry = entries.get(index, {"message": None, "error": "missing_result"})
            message = entry["message"]
            failed = entry.get("error") is not None or (message is not None and
                     message.get("verified") is not True and not message.get("plain"))
            if message is None and not failed:
                continue
            sender = str((message or item).get("sender_id", ""))
            if sender == self.owner.account_id:
                continue
            if failed:
                log.info("action=x_chat_decrypt_failed conversation=%s", conversation)
            text = "[message could not be decrypted]" if failed else message.get("text", "")
            images = [] if failed else message.get("images", [])
            raw = {**item, "encoded_event": encoded[index], "images": images}
            if request_id is not None:
                prefix = ("[message request, filtered by X as low quality] " if request_inbox == "low_quality"
                          else "[message request] ")
                if earlier and not output:
                    prefix += "[earlier messages not shown] "
                text = prefix + text
                raw.update({"message_request": True, "request_id": request_id, "request_inbox": request_inbox})
            elif message is not None and message.get("plain") and not failed:
                text = "[not encrypted] " + text
            identity = str(item["id"] if request_id is not None else (message or item).get("id", item.get("id", "")))
            raw["media"] = [{"kind": "x_chat", "conversation_id": canonical_conversation(conversation),
                             "event_id": identity, **{key: image.get(key) for key in
                             ("media_hash_key", "width", "height", "filename")},
                             "key_version": item.get("conversation_key_version") or (message or {}).get("conversation_key_version")}
                            for image in images]
            created_at = (message or {}).get("created_at") or item.get("created_at")
            if not created_at:
                log.info("action=x_chat_message_skipped conversation=%s", conversation)
                continue
            created = stamp(created_at)
            if request_id is not None and created < stamp(self.data["first_sync_start"]):
                continue
            output.append(InboundEvent("x", identity, "dm", conversation, sender, text, created, raw=raw, is_group=False))
        return output

    def poll(self, max_cost: float) -> tuple[list[InboundEvent], float, bool]:
        if not self.ready():
            return [], 0.0, True
        snapshot = deepcopy(self.data)
        now = aware(self.owner.clock())
        self.data.setdefault("first_sync_start", (now - timedelta(hours=24)).isoformat())
        sweep = self.data.setdefault("sweep", {"at": now.isoformat(),
            "start": self.data.get("synced_at") or (now - timedelta(hours=24)).isoformat(), "queue": [], "listed": False})
        try:
            while not sweep["listed"]:
                params: Json = {"unread_only": "true", "max_results": 50,
                    "chat_conversation.fields": "type,participant_ids,unread,last_read_event_id,newest_event_id"}
                if sweep.get("list_token"):
                    params["pagination_token"] = sweep["list_token"]
                result = self.owner.client.request("GET", "/2/chat/conversations", params=params)
                if result.get("errors"):
                    raise XError(200, "partial X Chat conversation list", unparsable=True)
                sweep["queue"].extend({**item, "id": canonical_conversation(str(item["id"]))} for item in records(result))
                meta = result.get("meta", {})
                sweep["has_message_requests"] = sweep.get("has_message_requests", False) or meta.get("has_message_requests") is True
                sweep["listed"] = not meta.get("has_more", False)
                token = meta.get("next_token")
                if not sweep["listed"] and (not token or token == sweep.get("list_token")):
                    raise XError(200, "invalid X Chat conversation pagination", unparsable=True)
                sweep["list_token"] = token
            listing: dict[str, Json] = {}
            for conversation in sweep["queue"]:
                identity = canonical_conversation(str(conversation["id"]))
                if conversation.get("type", "").lower() == "group":
                    log.info("action=x_chat_group_skipped conversation=%s", identity)
                    continue
                participants = conversation.get("participant_ids") or []
                participant = next((str(user) for user in participants if str(user) != self.owner.account_id), "")
                if not participant:
                    participant = next((user for user in identity.split(":") if user and user != self.owner.account_id), "")
                if not participant:
                    log.info("action=x_chat_conversation_skipped conversation=%s", identity)
                    continue
                newest = conversation.get("newest_event_id")
                listing[identity] = {"conversation": identity, "participant": participant,
                                     "newest_event_id": str(newest) if newest is not None else None,
                                     "unread": conversation.get("unread") is True}
            for identity in listing:
                self.data.get("requests", {}).pop(identity, None)
            previous = {item["conversation"]: item for item in self.data.get("listing", [])}
            for identity, state in self.data["conversations"].items():
                if state["segments"] and identity not in listing:
                    participant = next((user for user in identity.split(":") if user != self.owner.account_id), "")
                    listing[identity] = previous.get(identity, {"conversation": identity, "participant": participant,
                        "newest_event_id": state["top"], "unread": False})
            output = self._poll_requests() if sweep.get("has_message_requests") else []
            if self.stale:
                self.owner.data["chat"] = snapshot
                return [], 0.0, True
            self.data["listing"] = list(listing.values())
            self.data["synced_at"] = sweep["at"]
            del self.data["sweep"]
            self.checkpoint()
            return output, 0.0, True
        except XError as error:
            self.owner.data["chat"] = snapshot
            error.cost_usd = 0.0
            raise
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError, StopIteration, OSError):
            self.owner.data["chat"] = snapshot
            raise XError(200, "unparsable response from X Chat", unparsable=True, cost_usd=0) from None

    def read(self, conversation: str, count: int, max_cost: float) -> ToolResult:
        """Read newest activity, then durable segments, counting only visible messages."""
        item = next((item for item in self.data.get("listing", []) if item["conversation"] == conversation), None)
        state = self.read_state(conversation)
        fresh = item is not None and self.has_new(item)
        if not fresh and not state["segments"]:
            return ToolResult("No earlier unread messages", cost_usd=0)
        if not self.ready():
            return ToolResult("X Chat keys are stale; run x-chat unlock", error=True, cost_usd=0)
        spent = 0.0
        output: list[InboundEvent] = []
        price = self.owner.prices["chat_event_read"]
        segment = {"token": None, "floor": state["top"],
                   "floor_time": self.data["first_sync_start"] if state["top"] is None else None} if fresh else None
        uncertain = 0.0
        blocked = False
        try:
            while len(output) < count and (segment is not None or state["segments"]):
                if spent + price > max_cost + 1e-12:
                    blocked = True
                    break
                if segment is None:
                    segment = state["segments"][0]
                    fresh = False
                params: Json = {"max_results": 1, "chat_message_event.fields": EVENT_FIELDS}
                if segment["token"]:
                    params["pagination_token"] = segment["token"]
                uncertain = price
                try:
                    result = self.request_events(conversation, params)
                except XError as error:
                    uncertain = price if error.status is None or 200 <= error.status < 300 else 0.0
                    if not fresh and error.status is not None and 400 <= error.status < 500:
                        state["segments"].remove(segment)
                        log.info("action=x_chat_segment_dropped conversation=%s", conversation)
                        self.checkpoint()
                        segment = None
                        continue
                    raise
                page = records(result)
                if len(page) > 1:
                    raise XError(200, "X Chat ignored the event read size", unparsable=True)
                spent += len(page) * price
                uncertain = 0.0
                if result.get("errors"):
                    raise XError(200, "partial X Chat events response", unparsable=True)
                reached = False
                selected: list[Json] = []
                for entry in page:
                    if ((segment["floor"] is not None and int(entry["id"]) <= int(segment["floor"])) or
                            (segment["floor"] is None and segment["floor_time"] is not None and
                             stamp(entry["created_at"]) < stamp(segment["floor_time"]))):
                        reached = True
                        break
                    selected.append(entry)
                events = self.events(conversation, selected, result.get("meta", {}).get("conversation_key_events", []))
                if self.stale:
                    raise XError(400, "X Chat keys are stale; run x-chat unlock")
                token = result.get("meta", {}).get("next_token")
                if token and token == segment["token"]:
                    raise XError(200, "invalid X Chat event pagination", unparsable=True)
                if selected:
                    state["top"] = max([str(entry["id"]) for entry in selected] +
                                       ([state["top"]] if state["top"] is not None else []), key=int)
                if token and not reached:
                    if fresh and not any(saved is segment for saved in state["segments"]):
                        state["segments"].insert(0, segment)
                    segment["token"] = token
                else:
                    if any(saved is segment for saved in state["segments"]):
                        state["segments"].remove(segment)
                    segment = None
                # Persist bodies with progress; a crash before ToolResult delivery is recoverable.
                inbox = self.data.setdefault("received", [])
                for event in events:
                    data = asdict(event)
                    data["created_at"] = event.created_at.isoformat()
                    inbox.append(data)
                output.extend(events)
                self.checkpoint()
        except XError as error:
            error.cost_usd = spent + uncertain
            raise
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            raise XError(200, "unparsable response from X Chat", unparsable=True, cost_usd=spent + uncertain) from None
        return ToolResult({"read": len(output), "earlier_unread": bool(state["segments"]),
                           "budget_insufficient": blocked}, cost_usd=spent, events=tuple(output))

    def _remember_request(self, request: object) -> tuple[str, str] | None:
        """Record listed requests even when decoding is deferred by the poll limit."""
        if not isinstance(request, dict):
            log.info("action=x_chat_request_skipped conversation=")
            return None
        conversation, sender = request.get("conversation_id"), request.get("sender_id")
        if (not isinstance(conversation, str) or not conversation or not isinstance(sender, str) or
                not re.fullmatch(r"[0-9]+", sender) or sender == self.owner.account_id):
            log.info("action=x_chat_request_skipped conversation=%s", conversation if isinstance(conversation, str) else "")
            return None
        identity = canonical_conversation(conversation)
        self.data.setdefault("requests", {})[identity] = sender
        return identity, sender

    def _request_events(self, request: Json, inbox: str) -> list[InboundEvent]:
        target = self._remember_request(request)
        if target is None:
            return []
        identity, sender = target
        messages = request.get("message_events")
        encoded = [item for item in messages if isinstance(item, str) and item] if isinstance(messages, list) else []
        if not encoded:
            fallback = request.get("encoded_message_create_event")
            if not isinstance(fallback, str) or not fallback:
                log.info("action=x_chat_request_skipped conversation=%s", identity)
                return []
            encoded = [fallback]
        keys = request.get("conversation_key_events")
        keys = [item for item in keys if isinstance(item, str) and item] if isinstance(keys, list) else []
        decoded = self.decrypt([*encoded, *keys])
        if self.stale:
            return []
        saved = self.data["conversations"].get(identity, {}).get("top")
        newest = saved
        selected: dict[str, tuple[Json, Json]] = {}
        for entry in decoded:
            if entry["index"] >= len(encoded):
                continue
            message = entry.get("message")
            sequence = str((message or {}).get("sequence_id", ""))
            if not re.fullmatch(r"[0-9]+", sequence):
                log.info("action=x_chat_request_undecryptable conversation=%s", identity)
                continue
            newest = max((sequence, newest), key=int) if newest is not None else sequence
            if saved is not None and int(sequence) <= int(saved):
                continue
            try:
                if (stamp(message["created_at"]) < stamp(self.data["first_sync_start"]) or
                        message["sender_id"] == self.owner.account_id):
                    continue
                if not re.fullmatch(r"[0-9]+", message["sender_id"]):
                    raise ValueError("Invalid sender")
            except (KeyError, ValueError, TypeError, OverflowError):
                log.info("action=x_chat_request_skipped conversation=%s", identity)
                continue
            selected[sequence] = ({"id": sequence, "sender_id": message["sender_id"], "created_at": message["created_at"],
                                   "encoded_event": encoded[entry["index"]],
                                   "conversation_key_version": message.get("conversation_key_version")}, entry)
        ordered = [selected[sequence] for sequence in sorted(selected, key=int)]
        output = self.events(identity, [item for item, _ in ordered], [], sender, request_inbox=inbox,
                             earlier=request.get("has_more_events") is True and saved is None,
                             decoded=[{**entry, "index": index} for index, (_, entry) in enumerate(ordered)])
        if newest is not None:
            self.read_state(identity)["top"] = newest
        return output

    def _poll_requests(self) -> list[InboundEvent]:
        """Best-effort, free list reads; never query an individual request."""
        output: list[InboundEvent] = []
        active: set[str] = set()
        for inbox in ("you_may_know", "low_quality"):
            token: str | None = None
            try:
                for _ in range(5):
                    params: Json = {"inbox_type": inbox, "max_results": 50}
                    if token:
                        params["pagination_token"] = token
                    result = self.owner.client.request("GET", "/2/chat/message_requests", params=params)
                    if result.get("errors") or not isinstance(result.get("data", []), list):
                        raise XError(200, "partial X Chat request list", unparsable=True)
                    page = result.get("data", [])
                    for index, request in enumerate(page):
                        try:
                            events = self._request_events(request, inbox)
                            output.extend(events)
                            if events:
                                active.add(events[0].conversation_id)
                        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                            identity = request.get("conversation_id", "") if isinstance(request, dict) else ""
                            log.info("action=x_chat_request_skipped conversation=%s", identity)
                        if self.stale:
                            return output
                        if len(active) >= 10:
                            for deferred in page[index + 1:]:
                                self._remember_request(deferred)
                            return output
                    next_token = result.get("meta", {}).get("next_token")
                    if not next_token:
                        break
                    if next_token == token:
                        raise XError(200, "invalid X Chat request pagination", unparsable=True)
                    token = next_token
            except XError as error:
                log.info("action=x_chat_requests_failed status=%s", error.status)
            except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
                log.info("action=x_chat_requests_failed status=200")
        return output

    def _load_conversation_key(self, conversation: str, spent: list[float], size: int = 1) -> None:
        price = self.owner.prices["chat_event_read"]
        try:
            result = self.request_events(conversation, {"max_results": size, "chat_message_event.fields": EVENT_FIELDS})
            items = records(result)
        except XError as error:
            if error.status is None or 200 <= error.status < 300:
                spent[0] += size * price
            raise
        spent[0] += len(items) * price
        if result.get("errors"):
            raise XError(200, "partial X Chat events response", unparsable=True)
        self.decrypt([*[item["encoded_event"] for item in items], *result.get("meta", {}).get("conversation_key_events", [])])
        if self.stale:
            raise XError(400, "X Chat keys are stale; run x-chat unlock")

    def _encrypt(self, conversation: str, recipient: str, text: str, attachments: list[Json], spent: list[float]) -> tuple[str, Json]:
        try:
            return conversation, self.crypto.encrypt_text(conversation, text, attachments)
        except ChatCryptoError as error:
            if error.kind != "invalid_state":
                raise
        for size in (1, KEY_RETRY_EVENTS):
            self._load_conversation_key(conversation, spent, size)
            try:
                return conversation, self.crypto.encrypt_text(conversation, text, attachments)
            except ChatCryptoError as error:
                if error.kind != "invalid_state":
                    raise
        conversation = self._change_key(conversation, recipient)
        return conversation, self.crypto.encrypt_text(conversation, text, attachments)

    def _change_key(self, conversation: str, recipient: str) -> str:
        self.fetch_keys([self.owner.account_id, recipient])
        change = self.crypto.key_change(conversation)
        result = self.owner.client.request("POST", f"/2/chat/conversations/{recipient}/keys", body={
            key: change[key] for key in ("conversation_key_version", "conversation_participant_keys", "action_signatures")})
        conversation = canonical_conversation(result.get("data", {}).get("conversation_id", change.get("conversation_id", conversation)))
        return conversation

    def _append(self, session_id: str, conversation: str, media_hash_key: str, index: int, data: bytes) -> None:
        boundary = "vessel-" + secrets.token_hex(16)
        fields = {"media_hash_key": media_hash_key, "segment_index": str(index), "conversation_id": canonical_conversation(conversation)}
        body = b"".join((f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n").encode("utf-8")
                        for key, value in fields.items())
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"; filename=\"encrypted.bin\"\r\n"
                 "Content-Type: application/octet-stream\r\n\r\n").encode("ascii") + data + f"\r\n--{boundary}--\r\n".encode("ascii")
        self.owner.client.request_bytes("POST", f"/2/chat/media/upload/{session_id}/append", body=body,
                                        content_type="multipart/form-data; boundary=" + boundary)

    def _prepare(self, conversation: str, recipient: str, text: str, images: list[str], key: str, spent: list[float]) -> Json:
        sources: list[tuple[bytes, str, str]] = []
        attachments = []
        for identity in images:
            if self.owner.media_source is None:
                raise XError(400, "drawing media source is unavailable", cost_usd=spent[0])
            try:
                data, mime = self.owner.media_source(identity)
            except Exception:
                raise XError(400, "drawing bytes are unavailable", cost_usd=spent[0]) from None
            initialized = self.owner.client.request("POST", "/2/chat/media/upload/initialize", body={
                "conversation_id": canonical_conversation(conversation), "total_bytes": self.crypto.encrypted_size(len(data))})
            initialized_data = initialized.get("data")
            if not isinstance(initialized_data, dict):
                raise XError(200, "unparsable X Chat upload initialization", unparsable=True)
            media_hash_key = initialized_data.get("media_hash_key")
            session_id = initialized_data.get("session_id")
            if not isinstance(media_hash_key, str) or not media_hash_key or not isinstance(session_id, str) or not session_id:
                raise XError(200, "unparsable X Chat upload initialization", unparsable=True)
            width, height = dimensions(data)
            extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "bin")
            attachments.append({"attachment_type": "media", "media_hash_key": media_hash_key,
                                "width": width, "height": height, "filesize_bytes": len(data), "filename": f"image.{extension}"})
            sources.append((data, media_hash_key, session_id))
        conversation, payload = self._encrypt(conversation, recipient, text, attachments, spent)
        pending = {"conversation_id": conversation, "payload": payload, "uploaded": 0,
                   "uploads": [{"media_hash_key": media_hash_key, "session_id": session_id} for _, media_hash_key, session_id in sources]}
        self.data["pending"][key] = pending
        self.checkpoint()
        for data, media_hash_key, session_id in sources:
            encrypted = self.crypto.encrypt_file(data, payload["event_b64"], media_hash_key)
            num_parts = (len(encrypted) + CHUNK_SIZE - 1) // CHUNK_SIZE
            if not 1 <= num_parts <= 1000:
                raise XError(400, "X Chat upload requires between 1 and 1000 parts")
            for index, offset in enumerate(range(0, len(encrypted), CHUNK_SIZE)):
                self._append(session_id, conversation, media_hash_key, index, encrypted[offset:offset + CHUNK_SIZE])
            finalized = self.owner.client.request("POST", f"/2/chat/media/upload/{session_id}/finalize", body={
                "conversation_id": canonical_conversation(conversation), "media_hash_key": media_hash_key,
                "num_parts": str(num_parts), "message_id": payload["message_id"]})
            finalized_data = finalized.get("data")
            if not isinstance(finalized_data, dict) or finalized_data.get("success") is not True:
                raise XError(200, "X Chat upload finalization failed", unparsable=True)
            spent[0] += self.owner.prices["media_upload"]
            pending["uploaded"] += 1
            self.checkpoint()
        pending["ready"] = True
        self.checkpoint()
        return pending

    def send(self, call: ToolCall, scope: Scope) -> ToolResult:
        args = call.arguments
        text, images = args.get("text", ""), args.get("images", [])
        if len(text.encode("utf-8")) > 11000:
            return ToolResult("X Chat text is too long (maximum 11000 UTF-8 bytes)", error=True, cost_usd=0)
        key = pending_key(scope.conversation_id, text, images)
        spent = [0.0]
        outbound = False
        try:
            if not self.ready():
                return ToolResult("X Chat keys are stale; run x-chat unlock", error=True, cost_usd=0)
            requests = self.data.get("requests", {})
            if scope.conversation_id in requests:
                self.fetch_keys([scope.user_id])
                if not self.public_keys.get(scope.user_id):
                    return ToolResult("This person has not set up X Chat, so an encrypted reply is not possible",
                                      error=True, cost_usd=0)
                try:
                    self.owner.client.request("POST", f"/2/chat/message_requests/{scope.user_id}/accept")
                except XError as error:
                    if error.status != 404:
                        raise
                del requests[scope.conversation_id]
                self.checkpoint()
            pending = self.data["pending"].get(key)
            if pending is not None and not pending.get("ready"):
                # A partial upload cannot be sent; a fresh upload gets fresh hash keys.
                pending = None
            if pending is None:
                pending = self._prepare(scope.conversation_id, scope.user_id, text, images, key, spent)
            for retry in range(2):
                conversation, payload = pending["conversation_id"], pending["payload"]
                outbound = True
                try:
                    result = self.owner.client.request("POST", f"/2/chat/conversations/{api_conversation(conversation)}/messages",
                                                       body={field: payload[field] for field in SEND_FIELDS})
                    if not isinstance(result.get("data"), dict):
                        raise XError(200, "unparsable X Chat message response", unparsable=True)
                    del self.data["pending"][key]
                    self.checkpoint()
                    return ToolResult({"message_id": payload["message_id"]}, cost_usd=self.owner.prices["chat_send"] + spent[0])
                except XError as error:
                    if retry or not any(code in error.says for code in ("conversation-key-out-of-date", "recipient-key-changed")):
                        raise
                    outbound = False
                    self.fetch_keys([self.owner.account_id, scope.user_id], refresh=True)
                    if self.stale:
                        raise XError(400, "X Chat keys are stale; run x-chat unlock") from None
                    conversation = self._change_key(conversation, scope.user_id)
                    # New message IDs require new media hash keys and new ciphertext too.
                    pending = self._prepare(conversation, scope.user_id, text, images, key, spent)
        except ChatCryptoError as error:
            raise XError(400, "X Chat crypto error: " + error.kind, cost_usd=spent[0]) from None
        except XError as error:
            uncertain = error.status is None or error.status >= 500 or 200 <= error.status < 300
            error.cost_usd = spent[0] + (self.owner.prices["chat_send"] if outbound and uncertain else 0)
            error.writes, error.target, error.person = outbound, scope.user_id, scope.user_id
            raise
        except (ValueError, TypeError, KeyError, AttributeError, ImportError):
            raise XError(400, "X Chat encryption or upload data is unavailable", cost_usd=spent[0]) from None
        raise AssertionError("Unreachable X Chat send retry")

    def reconcile(self, args: Json) -> ReconcileResult:
        pending = self.data["pending"].get(pending_key(args.get("conversation_id", ""), args.get("text", ""), args.get("images", [])))
        if pending is None:
            return ReconcileResult("not_sent", cost_usd=0)
        if not self.ready():
            return ReconcileResult("unknown", cost_usd=0)
        worst = 10 * self.owner.prices["chat_event_read"]
        spent = 0.0
        try:
            result = self.request_events(pending["conversation_id"], {"max_results": 10, "chat_message_event.fields": EVENT_FIELDS})
            items = records(result)
            spent = len(items) * self.owner.prices["chat_event_read"]
            if result.get("errors"):
                return ReconcileResult("unknown", cost_usd=spent)
            decoded = self.decrypt([*[item["encoded_event"] for item in items], *result.get("meta", {}).get("conversation_key_events", [])])
            identity = pending["payload"]["message_id"]
            if any(entry.get("message", {}).get("id") == identity for entry in decoded if entry.get("message") and not entry.get("error")):
                key = pending_key(args.get("conversation_id", ""), args.get("text", ""), args.get("images", []))
                del self.data["pending"][key]
                self.checkpoint()
                return ReconcileResult("sent", {"message_id": identity}, spent)
            return ReconcileResult("not_sent", cost_usd=spent)
        except XError as error:
            return ReconcileResult("unknown", cost_usd=spent + (worst if not spent and (error.status is None or 200 <= error.status < 300) else 0))

    def mark_read(self, scope: Scope) -> None:
        if self.stale or scope.conversation_id in self.data.get("requests", {}):
            return
        try:
            self.owner.client.request("POST", f"/2/chat/conversations/{api_conversation(scope.conversation_id)}/read", body={})
        except Exception:
            log.info("action=x_chat_mark_read_failed")
