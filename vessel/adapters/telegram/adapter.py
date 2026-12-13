"""Free private messaging with durable collection and explicit inbox opens."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
from typing import Callable

from vessel.adapters.telegram.client import TelegramClient, TelegramError
from vessel.adapters.telegram import inbox
from vessel.adapters.telegram.messages import convert
from vessel.http import Transport
from vessel.images.common import MAX_IMAGE_BYTES, checked_image, dimensions
from vessel.types import (BackoffSignal, FetchedImage, InboundEvent, Json, OpenedConversation,
                          PollResult, ReconcileResult, Scope, ToolCall, ToolResult, ToolSpec, aware)

log = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def schema(properties: Json, required: list[str]) -> Json:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


class TelegramAdapter:
    name = "telegram"
    label = "Telegram"
    streams = ("messages",)
    can_reconcile = False
    private_hint = ('Telegram shows unread counts. A message that is only "/start" '
                    'is the button people press to begin a chat.')

    def __init__(self, settings: Json, data_dir: Path, token: str, transport: Transport | None = None, *,
                 clock: Callable[[], datetime] = utcnow,
                 media_source: Callable[[str], tuple[bytes, str]] | None = None) -> None:
        self.client = TelegramClient(token, transport)
        self.path = data_dir / "telegram_inbox.json"
        self.collect_minutes = settings.get("collect_minutes", 10)
        self.clock = clock
        self.media_source = media_source
        self.dry_run = False
        self.owner_id: str | None = None
        self.data: Json = {}
        # Delay loading (and corrupt-file recovery) until the core has set dry_run.
        self._inbox: Json | None = None

    @property
    def mailbox(self) -> Json:
        if self._inbox is None:
            self._inbox = inbox.load(self.path, aware(self.clock()), dry_run=self.dry_run)
        return self._inbox

    def _contacts(self) -> Json:
        contacts = self.data.setdefault("contacts", {})
        # A crash may persist an inbox page before state.json; recover its metadata.
        for identity, conversation in self.mailbox["conversations"].items():
            messages = conversation["messages"]
            if messages:
                stamp = max(item["created_at"] for item in messages)
                value = contacts.setdefault(identity, {"name": conversation["name"], "last_in": None, "last_out": None})
                if stamp >= (value.get("last_in") or ""):
                    value.update(name=conversation["name"], last_in=stamp)
        inbox.trim_contacts(contacts, self.owner_id)
        return contacts

    def _save(self, value: Json) -> None:
        inbox.save(self.path, value, dry_run=self.dry_run)
        self._inbox = value

    def _fetch(self) -> None:
        if self.dry_run:
            return
        self._contacts()
        for _ in range(20):
            offset = self.mailbox["offset"]
            page = self.client.request("getUpdates", {"timeout": 0, "limit": 100,
                "allowed_updates": ["message"], "offset": offset})
            if not isinstance(page, list):
                raise self.client.error(200, "unparsable Telegram updates", unparsable=True)
            if not page:
                # Confirmed updates are drained; future IDs may restart below this offset.
                if offset:
                    updated = deepcopy(self.mailbox)
                    updated["offset"] = 0
                    self._save(updated)
                return
            updated = deepcopy(self.mailbox)
            contacts = deepcopy(self.data.get("contacts", {}))
            next_offset: int | None = None
            for update in page:
                if not isinstance(update, dict) or type(update.get("update_id")) is not int or update["update_id"] < 0:
                    log.info("action=telegram_message_skipped")
                    continue
                next_offset = max(next_offset or 0, update["update_id"] + 1)
                try:
                    message = update.get("message")
                    if message is None:
                        continue
                    if not isinstance(message, dict):
                        raise ValueError
                    converted = convert(message)
                    if converted is None:
                        continue
                    event, name = converted
                    conversation = updated["conversations"].setdefault(event.conversation_id,
                        {"name": name, "messages": [], "dropped": 0, "opened": False})
                    conversation["name"] = name
                    if not any(item["event_id"] == event.event_id for item in conversation["messages"]):
                        if not conversation["messages"]:
                            conversation["opened"] = False
                        conversation["messages"].append(inbox.event_data(event))
                    contact = contacts.setdefault(event.author_id, {"name": name, "last_in": None, "last_out": None})
                    stamp = event.created_at.isoformat()
                    if stamp >= (contact.get("last_in") or ""):
                        contact.update(name=name, last_in=stamp)
                except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
                    log.info("action=telegram_message_skipped")
            if next_offset is None:
                return  # A malformed page without an update ID cannot be acknowledged safely.
            updated["offset"] = next_offset
            inbox.trim(updated, self.owner_id)
            inbox.trim_contacts(contacts, self.owner_id)
            self._save(updated)
            self.data["contacts"] = contacts
            # Only the next request acknowledges this page, after both messages and offset are durable.

    def collect(self, now: datetime) -> None:
        aware(now)
        self._fetch()

    def poll(self, state: Json) -> PollResult:
        self.data = state.get("data", self.data)
        self._fetch()
        return PollResult(cost_usd=0)

    def public_tools(self) -> list[ToolSpec]:
        return [ToolSpec("telegram_dm_open", "Open a listed conversation or a known contact, even with no unread messages. "
                "Bodies stay out of the main session; a private session runs after this session ends. "
                "The optional note is shown inside that private session.",
                schema({"conversation": {"type": "string"}, "count": {"type": "integer", "minimum": 1, "default": 10},
                        "note": {"type": "string", "maxLength": 500}}, ["conversation"]), price_usd=0),
            ToolSpec("telegram_dm_contacts", "List recent contacts. Telegram only lets you message people who have first messaged you.",
                     schema({}, []), price_usd=0)]

    def conversation_tools(self) -> list[ToolSpec]:
        return [ToolSpec("telegram_dm_reply", "Reply to this private conversation; code fixes the recipient. "
                "Plain text only; Markdown is not rendered. Maximum 4096 UTF-16 code units; "
                "with images, maximum 1024 UTF-16 code units and 10 images. Images are drawing IDs or names.",
                schema({"text": {"type": "string"}, "images": {"type": "array", "items": {"type": "string"}, "maxItems": 10}}, []),
                writes=True, price_usd=0),
            ToolSpec("telegram_dm_read_more", "Read the latest remaining unread messages; code fixes the conversation.",
                     schema({"count": {"type": "integer", "minimum": 1}}, ["count"]), price_usd=0)]

    def validate(self, call: ToolCall) -> str | None:
        args = call.arguments
        if not isinstance(args, dict):
            return "Telegram tool arguments must be an object"
        if call.name in {"telegram_dm_open", "telegram_dm_read_more"}:
            count = args.get("count", 10 if call.name == "telegram_dm_open" else None)
            if type(count) is not int or count < 1:
                return "Count must be an integer of at least 1"
        if call.name == "telegram_dm_open":
            if not isinstance(args.get("conversation"), str):
                return "Conversation must be a known Telegram contact"
            note = args.get("note", "")
            if not isinstance(note, str) or len(note) > 500:
                return "Note must be a string of at most 500 characters"
        if call.name == "telegram_dm_reply":
            text, images = args.get("text", ""), args.get("images", [])
            if not isinstance(text, str):
                return "Text must be a string"
            if not isinstance(images, list) or any(not isinstance(item, str) or not item for item in images):
                return "Images must be a list of drawing IDs or names"
            if len(images) > 10:
                return "Telegram allows at most 10 images per reply"
            maximum = 1024 if images else 4096
            if len(text.encode("utf-16-le", errors="surrogatepass")) // 2 > maximum:
                return f"Telegram text exceeds {maximum} UTF-16 code units"
            if not images and not text.strip():
                return "Text is required without images"
        return None

    def private_listing(self) -> list[Json]:
        self._contacts()
        result = []
        for identity, conversation in self.mailbox["conversations"].items():
            messages = conversation["messages"]
            if not messages:
                continue
            item = {"conversation": identity, "participant": identity,
                    "newest_at": max(message["created_at"] for message in messages),
                    "unread_count": len(messages), "display_name": conversation["name"]}
            if conversation["opened"]:
                item["earlier_unread"] = True
            result.append(item)
        result.sort(key=lambda item: item["newest_at"], reverse=True)
        result.sort(key=lambda item: item["participant"] != self.owner_id)
        return result

    def _read(self, identity: str, count: int, *, opened: bool, note: str = "") -> ToolResult:
        updated = deepcopy(self.mailbox)
        conversation = updated["conversations"].get(identity)
        messages = sorted(conversation["messages"], key=inbox.message_key) if conversation else []
        selected = messages[-count:]
        result: Json = {"read": len(selected), "earlier_unread": max(0, len(messages) - len(selected))}
        if conversation:
            if conversation["dropped"]:
                result["dropped"] = conversation["dropped"]
            conversation.update(opened=True, dropped=0)
            self._save(updated)
        if opened:
            result["message"] = "This conversation will be processed after this session ends"
        return ToolResult(result, cost_usd=0, events=tuple(inbox.event_from(item) for item in selected),
                          opened=(OpenedConversation(identity, identity, note or None),) if opened else ())

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        invalid = self.validate(call)
        if invalid:
            return ToolResult(invalid, error=True, cost_usd=0)
        args = call.arguments
        if call.name in {"telegram_dm_open", "telegram_dm_contacts"}:
            if scope.kind != "main":
                return ToolResult("This tool is only available in the main session", error=True, cost_usd=0)
            contacts = self._contacts()
            if call.name == "telegram_dm_contacts":
                identities = sorted(contacts, key=lambda identity: inbox.last_contact(contacts[identity]), reverse=True)
                identities.sort(key=lambda identity: identity != self.owner_id)
                return ToolResult({"contacts": [{"conversation": identity,
                    "calls_themselves": contacts[identity]["name"], "last_message_at": inbox.last_contact(contacts[identity]) or None,
                    **({"owner": True} if identity == self.owner_id else {})} for identity in identities[:50]],
                    "total": len(identities)}, cost_usd=0)
            identity = args["conversation"]
            if identity not in contacts and identity not in self.mailbox["conversations"]:
                return ToolResult("Unknown Telegram conversation; choose a listed conversation or contact", error=True, cost_usd=0)
            try:
                self._fetch()
            except Exception:
                log.info("action=telegram_open_fetch_failed")
            return self._read(identity, args.get("count", 10), opened=True, note=args.get("note", ""))
        if (scope.kind != "dm" or scope.platform != self.name or not scope.user_id.isascii()
                or not scope.user_id.isdigit() or scope.conversation_id != scope.user_id
                or args.get("conversation_id", scope.conversation_id) != scope.conversation_id
                or args.get("recipient_id", scope.user_id) != scope.user_id):
            return ToolResult("Telegram private recipient does not match the session", error=True, cost_usd=0)
        if call.name == "telegram_dm_read_more":
            try:
                self._fetch()
            except Exception:
                log.info("action=telegram_read_more_fetch_failed")
            return self._read(scope.conversation_id, args["count"], opened=False)
        if call.name == "telegram_dm_reply":
            if self.dry_run:
                return ToolResult({"dry_run": True}, cost_usd=0)
            return self._send(scope, args.get("text", ""), args.get("images", []))
        return ToolResult("Unknown Telegram tool", error=True, cost_usd=0)

    def _send(self, scope: Scope, text: str, images: list[str]) -> ToolResult:
        files = []
        for index, identity in enumerate(images):
            try:
                if self.media_source is None:
                    raise ValueError
                data, mime = self.media_source(identity)
                if (not isinstance(data, bytes) or not data
                        or mime not in {"image/png", "image/jpeg", "image/webp"}):
                    raise ValueError
            except Exception:
                raise self.client.error(400, "Image bytes are unavailable or unsupported",
                                        writes=True, target=scope.user_id) from None
            files.append(("photo" if len(images) == 1 else f"photo{index}", data, mime))
        params: Json = {"chat_id": scope.conversation_id}
        if not images:
            method = "sendMessage"
            params["text"] = text
        elif len(images) == 1:
            method = "sendPhoto"
            params["caption"] = text
        else:
            method = "sendMediaGroup"
            params["media"] = json.dumps([{"type": "photo", "media": f"attach://photo{index}",
                                          **({"caption": text} if index == 0 else {})}
                                         for index in range(len(images))], ensure_ascii=False)
        result = self.client.request(method, params, writes=True, target=scope.user_id, files=files or None)
        items = result if len(images) > 1 else [result]
        if (not isinstance(items, list) or len(items) != max(1, len(images))
                or any(not isinstance(item, dict) or type(item.get("message_id")) is not int
                       or item["message_id"] <= 0 for item in items)):
            raise self.client.error(200, "unparsable Telegram send result", writes=True,
                                    target=scope.user_id, unparsable=True)
        contact = self.data.setdefault("contacts", {}).setdefault(scope.user_id,
            {"name": "", "last_in": None, "last_out": None})
        contact["last_out"] = aware(self.clock()).astimezone(timezone.utc).isoformat()
        inbox.trim_contacts(self.data["contacts"], self.owner_id)
        identities = [item["message_id"] for item in items]
        return ToolResult({"message_id": identities if len(images) > 1 else identities[0]}, cost_usd=0)

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None:
        if self.dry_run or not events:
            return
        identities = {event.event_id for event in events if event.platform == self.name}
        updated = deepcopy(self.mailbox)
        for identity, conversation in list(updated["conversations"].items()):
            conversation["messages"] = [item for item in conversation["messages"] if item["event_id"] not in identities]
            if not conversation["messages"] and not conversation["dropped"]:
                del updated["conversations"][identity]
        self._save(updated)

    def fetch_image(self, source: Json, *, original: bool) -> FetchedImage:
        if self.dry_run:
            raise self.client.error(400, "Telegram images are unavailable in dry-run")
        if source.get("kind") != "telegram_photo" or not isinstance(source.get("file_id"), str):
            raise self.client.error(400, "Unsupported Telegram image source")
        result = self.client.request("getFile", {"file_id": source["file_id"]})
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            raise self.client.error(200, "unparsable Telegram file result", unparsable=True)
        size = result.get("file_size")
        if type(size) is int and size > MAX_IMAGE_BYTES:
            raise self.client.error(400, "Image exceeds 5 MB")
        data = self.client.download(result["file_path"])
        try:
            mime = checked_image(data)
        except ValueError as error:
            raise self.client.error(400, str(error)) from None
        width, height = dimensions(data)
        return FetchedImage(data, mime, "photo", None, 0, width, height)

    def price(self, call: ToolCall) -> float:
        return 0.0

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        return ReconcileResult("unknown", cost_usd=0)

    def classify_error(self, err: Exception) -> BackoffSignal:
        if not isinstance(err, TelegramError):
            return BackoffSignal("unknown", says="unexpected Telegram adapter error", outcome="not_sent")
        now = aware(self.clock())
        status, writes = err.status, err.writes
        values = {"status": status, "says": self.client.clean(err.says), "outcome": "not_sent"}
        if status == 429:
            seconds = err.retry_after if err.retry_after is not None else 60
            until = now + timedelta(seconds=seconds)
            return BackoffSignal("target_stop" if writes else "global_pause", target=err.target if writes else None,
                                 until=until, **values)
        if err.download and status is not None and 400 <= status < 500:
            return BackoffSignal("none", **values)
        if status == 403 and writes:
            return BackoffSignal("target_stop", target=err.target, until=now + timedelta(hours=24), **values)
        if status in {401, 404, 409}:
            until = now + (timedelta(minutes=30) if status == 409 else timedelta(hours=1))
            return BackoffSignal("global_pause", until=until, **values)
        if status is not None and 400 <= status < 500:
            return BackoffSignal("none", **values)
        return BackoffSignal("unknown", **{**values, "outcome": "unknown" if writes else "not_sent"})
