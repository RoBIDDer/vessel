"""Local group collection and transient mention windows, never mirrored state."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
from uuid import uuid4

from vessel.adapters.telegram.client import TelegramClient, TelegramError
from vessel.adapters.telegram.messages import body, display_name, numeric
from vessel.core.state import private_mode, write_json
from vessel.types import InboundEvent, Json, aware

log = logging.getLogger(__name__)
MAX_MESSAGES = 3000
MAX_AGE = timedelta(days=7)
MAX_SEEN = 20
CONTENT_FIELDS = {"text", "caption", "photo", "voice", "video", "video_note", "audio",
                  "animation", "sticker", "document", "location", "contact", "poll", "dice",
                  "game", "venue", "story", "paid_media"}


def group_id(value: object) -> str:
    if type(value) is not int or value >= 0:
        raise ValueError("Invalid Telegram group ID")
    return str(value)


def title(value: object) -> str:
    return display_name({"first_name": value if isinstance(value, str) else ""})


def key(item: Json) -> tuple[datetime, int]:
    return aware(datetime.fromisoformat(item["created_at"])), item["message_id"]


def event_id(item: Json) -> str:
    return f'{item["chat_id"]}:{item["message_id"]}'


def ordered(items: list[Json]) -> list[Json]:
    return sorted(items, key=lambda item: (item["thread_id"] or 0, *key(item)))


def mentions(message: Json, bot_id: str, username: str) -> bool:
    reply = message.get("reply_to_message")
    if isinstance(reply, dict) and "forum_topic_created" not in reply:
        sender = reply.get("from")
        if isinstance(sender, dict) and type(sender.get("id")) is int and str(sender["id"]) == bot_id:
            return True
    if "forward_origin" in message:
        return False
    for field_name, entity_name in (("text", "entities"), ("caption", "caption_entities")):
        text = message.get(field_name, "")
        entities = message.get(entity_name, [])
        if not isinstance(text, str) or not isinstance(entities, list):
            continue
        encoded = text.encode("utf-16-le", errors="surrogatepass")
        for entity in entities:
            if not isinstance(entity, dict):
                continue
            offset, length = entity.get("offset"), entity.get("length")
            if (type(offset) is not int or type(length) is not int or offset < 0 or length < 1
                    or (offset + length) * 2 > len(encoded)):
                continue
            value = encoded[offset * 2:(offset + length) * 2].decode("utf-16-le", errors="surrogatepass").lower()
            kind = entity.get("type")
            if kind == "mention" and value == "@" + username.lower():
                return True
            if kind == "bot_command" and value.startswith("/") and value.endswith("@" + username.lower()):
                return True
            user = entity.get("user")
            if (kind == "text_mention" and isinstance(user, dict) and type(user.get("id")) is int
                    and str(user["id"]) == bot_id):
                return True
    return False


def convert(message: Json, bot_id: str, username: str) -> Json | None:
    if not CONTENT_FIELDS.intersection(message):
        return None  # Membership, pinning, renaming and topic service messages have no body.
    sender_chat = message.get("sender_chat")
    sender = message.get("from")
    if isinstance(sender_chat, dict):
        identity = sender_chat.get("id")
        if type(identity) is not int or not identity:
            raise ValueError("Invalid Telegram sender chat")
        author, name = str(abs(identity)), title(sender_chat.get("title"))[:52] + " (anonymous)"
    elif isinstance(sender, dict) and sender.get("is_bot") is False:
        author, name = numeric(sender["id"]), display_name(sender)
    else:
        return None
    actual = group_id(message["chat"]["id"])
    identity = int(numeric(message["message_id"]))
    stamp = message["date"]
    if type(stamp) is not int:
        raise ValueError("Invalid Telegram group timestamp")
    text = body(message)
    reply = message.get("reply_to_message")
    ref_id = None
    if isinstance(reply, dict) and "forum_topic_created" not in reply:
        number = numeric(reply["message_id"])
        replied_by = reply.get("from")
        own = isinstance(replied_by, dict) and str(replied_by.get("id")) == bot_id
        excerpt = " ".join(body(reply).splitlines())[:100]
        text = f'[replying to {"your message " if own else ""}{number}: "{excerpt}"]\n' + text
        ref_id = actual + ":" + number
    file_id = None
    photos = message.get("photo")
    if photos:
        if not isinstance(photos, list) or any(not isinstance(photo, dict) for photo in photos):
            raise ValueError("Invalid Telegram group photo")
        photo = max(photos, key=lambda item: int(item.get("width", 0)) * int(item.get("height", 0)))
        file_id = photo.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            raise ValueError("Invalid Telegram group photo ID")
    thread = message.get("message_thread_id") if message.get("is_topic_message") is True else None
    if thread is not None:
        numeric(thread)
    return {"message_id": identity, "chat_id": actual, "created_at": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
            "author_id": author, "name": name, "text": text, "file_id": file_id, "thread_id": thread,
            "mention": mentions(message, bot_id, username), "seen": False, "own": False, "ref_id": ref_id,
            "anonymous": isinstance(sender_chat, dict)}


def empty() -> Json:
    return {"groups": {}, "aliases": {}, "seen": {}, "recent": []}


def load(path: Path, now: datetime, *, dry_run: bool, readonly: bool = False) -> Json:
    if not path.exists():
        return empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or any(not isinstance(data.get(name), dict) for name in ("groups", "aliases", "seen")):
            raise ValueError
        recent = data.setdefault("recent", [])
        if (not isinstance(recent, list) or len(recent) > 100
                or any(not isinstance(identity, str) or not re.fullmatch(r"-[1-9][0-9]*:[1-9][0-9]*", identity) for identity in recent)):
            raise ValueError
        for actual, canonical in data["aliases"].items():
            if not re.fullmatch(r"-[1-9][0-9]*", actual) or not isinstance(canonical, str) or not re.fullmatch(r"-[1-9][0-9]*", canonical):
                raise ValueError
        for identity, seen in data["seen"].items():
            if (not re.fullmatch(r"-[1-9][0-9]*", identity) or not isinstance(seen, dict)
                    or not isinstance(seen["name"], str)):
                raise ValueError
            aware(datetime.fromisoformat(seen["at"]))
        for identity, group in data["groups"].items():
            if (not re.fullmatch(r"-[1-9][0-9]*", identity) or not isinstance(group, dict)
                    or not isinstance(group["name"], str) or not re.fullmatch(r"-[1-9][0-9]*", group["chat_id"])
                    or type(group["dropped"]) is not int or group["dropped"] < 0 or not isinstance(group["messages"], list)):
                raise ValueError
            ids: set[str] = set()
            for item in group["messages"]:
                if (not isinstance(item, dict) or type(item["message_id"]) is not int or item["message_id"] <= 0
                        or not isinstance(item["chat_id"], str) or not re.fullmatch(r"-[1-9][0-9]*", item["chat_id"])
                        or not isinstance(item["author_id"], str) or not re.fullmatch(r"[1-9][0-9]*", item["author_id"])
                        or any(not isinstance(item[name], str) for name in ("name", "text"))
                        or any(type(item[name]) is not bool for name in ("mention", "seen", "own"))
                        or type(item.get("anonymous", False)) is not bool
                        or (item["file_id"] is not None and not isinstance(item["file_id"], str))
                        or (item["thread_id"] is not None and (type(item["thread_id"]) is not int or item["thread_id"] <= 0))
                        or (item.get("ref_id") is not None and not isinstance(item["ref_id"], str))
                        or event_id(item) in ids):
                    raise ValueError
                key(item)
                ids.add(event_id(item))
        return data
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError):
        if not dry_run and not readonly:
            stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
            destination = path.with_name(f"telegram_groups.bad-{stamp}.json")
            os.replace(path, destination)
            private_mode(destination)
        if not readonly:
            log.info("action=telegram_groups_invalid")
        return empty()
    except OSError:
        if readonly:
            return empty()
        raise


def trim(data: Json, now: datetime) -> None:
    for group in data["groups"].values():
        messages = sorted(group["messages"], key=key)
        recent = [item for item in messages if key(item)[0] >= now - MAX_AGE][-MAX_MESSAGES:]
        retained = {event_id(item) for item in recent}
        group["dropped"] += sum(item["mention"] and not item["seen"] for item in messages if event_id(item) not in retained)
        group["messages"] = recent
    seen = data["seen"]
    for identity in sorted(reversed(seen), key=lambda identity: aware(datetime.fromisoformat(seen[identity]["at"])), reverse=True)[MAX_SEEN:]:
        del seen[identity]


def check(client: TelegramClient, configured: list[str], path: Path, me: object) -> tuple[bool, list[str]]:
    """Read-only diagnostics; never collect or quarantine local messages."""
    data = load(path, datetime.now(timezone.utc), dry_run=True, readonly=True)
    lines: list[str] = []
    passed, non_admin = True, False
    bot_id = me.get("id") if isinstance(me, dict) else None
    for identity in configured:
        actual = data["groups"].get(identity, {}).get("chat_id", identity)
        try:
            if type(bot_id) is not int or bot_id <= 0:
                raise client.error(200, "unparsable Telegram bot identity", unparsable=True)
            chat = client.request("getChat", {"chat_id": actual})
            member = client.request("getChatMember", {"chat_id": actual, "user_id": bot_id})
            if (not isinstance(chat, dict) or not isinstance(chat.get("title"), str) or not isinstance(member, dict)
                    or member.get("status") not in {"creator", "administrator", "member", "restricted", "left", "kicked"}):
                raise client.error(200, "unparsable Telegram group information", unparsable=True)
            status = member["status"]
            non_admin |= status not in {"creator", "administrator"}
            if status in {"left", "kicked"}:
                lines.append(f"Telegram group {identity}: the bot is not in this group")
                passed = False
            elif status == "restricted" and member.get("can_send_messages") is not True:
                lines.append(f"Telegram group {identity}: the bot cannot send messages here")
                passed = False
            else:
                lines.append(f'Telegram group {identity} "{client.clean(title(chat["title"]))}": ok')
        except TelegramError as error:
            status = error.status if error.status is not None else "unavailable"
            lines.append(f"Telegram group {identity}: check failed; HTTP {status}; {client.clean(error.says)}")
            passed = False
        except Exception:
            lines.append(f"Telegram group {identity}: check failed; HTTP unavailable; Telegram check failed")
            passed = False
    if (non_admin and isinstance(me, dict) and me.get("can_read_all_group_messages") is not True):
        lines.append("Telegram: privacy mode is on, so most group messages cannot be collected. "
                     "Send /setprivacy to @BotFather, choose Disable, then remove the bot from the group and add it again.")
    for identity, seen in data["seen"].items():
        if identity not in configured and data["aliases"].get(identity, identity) not in configured:
            lines.append(f'Telegram: also seen in group {identity} "{client.clean(title(seen["name"]))}" '
                         "(not in adapters.telegram.groups)")
    return passed, lines


@dataclass
class Window:
    initial: list[Json]
    shown: set[str] = field(default_factory=set)
    mentions: dict[str, Json] = field(default_factory=dict)


class GroupStore:
    def __init__(self, path: Path, configured: list[str]) -> None:
        self.path = path
        self.configured = tuple(configured)
        self.dry_run = False
        self._data: Json | None = None
        self.windows: dict[str, Window] = {}

    def data(self, now: datetime) -> Json:
        if self._data is None:
            self._data = load(self.path, now, dry_run=self.dry_run)
        return self._data

    def save(self, value: Json) -> None:
        if not self.dry_run:
            write_json(self.path, value)
        self._data = value

    def canonical(self, actual: str, data: Json) -> str | None:
        if actual in self.configured:
            return actual
        identity = data["aliases"].get(actual, actual)
        return identity if identity in self.configured else None

    def migrate(self, data: Json, identity: str, actual: str, *, clear: bool = True) -> None:
        if actual in self.configured and actual != identity:
            return
        group = data["groups"].setdefault(identity, {"name": "", "chat_id": identity, "messages": [], "dropped": 0})
        if actual == group["chat_id"]:
            return  # Both migration service updates (and replayed pages) are idempotent.
        data["aliases"][actual] = identity
        group["chat_id"] = actual
        data["seen"].pop(actual, None)
        if clear:
            group["dropped"] += sum(item["mention"] and not item["seen"] for item in group["messages"])
            group["messages"] = []

    def receive(self, data: Json, message: Json, now: datetime, bot_id: str, username: str) -> None:
        chat = message["chat"]
        actual = group_id(chat["id"])
        identity = self.canonical(actual, data)
        if "migrate_from_chat_id" in message:
            original = self.canonical(group_id(message["migrate_from_chat_id"]), data)
            if original is not None:
                self.migrate(data, original, actual)
                data["groups"][original]["name"] = title(chat.get("title"))
                return
        if identity is not None and "migrate_to_chat_id" in message:
            self.migrate(data, identity, group_id(message["migrate_to_chat_id"]))
            return
        if identity is None:
            name = title(chat.get("title"))
            seen = data["seen"].get(actual)
            if seen is None or seen["name"] != name or now - aware(datetime.fromisoformat(seen["at"])) >= timedelta(hours=1):
                data["seen"].pop(actual, None)
                data["seen"][actual] = {"name": name, "at": now.isoformat()}
            return
        group = data["groups"].setdefault(identity, {"name": "", "chat_id": actual, "messages": [], "dropped": 0})
        group["name"] = title(chat.get("title"))
        item = convert(message, bot_id, username)
        if item is not None:
            identity = event_id(item)
            if identity not in data["recent"] and not any(event_id(old) == identity for old in group["messages"]):
                group["messages"].append(item)
            # One getUpdates page has at most 100 entries. Retain body-free IDs even
            # when trimming removes its messages before the inbox offset is saved.
            data["recent"] = [old for old in data["recent"] if old != identity][-99:] + [identity]

    def listing(self, now: datetime, owner: str | None) -> list[Json]:
        data = self.data(now)
        result = []
        for identity in self.configured:
            group = data["groups"].get(identity)
            if not group:
                continue
            pending = [item for item in group["messages"] if item["mention"] and not item["seen"]]
            if pending:
                result.append({"conversation": identity, "title": title(group["name"]), "mentions": len(pending),
                    "newest_at": max(key(item)[0] for item in pending).isoformat(), "dropped": group["dropped"],
                    "owner_mentioned": any(item["author_id"] == owner and not item.get("anonymous") for item in pending)})
        result.sort(key=lambda item: item["newest_at"], reverse=True)
        result.sort(key=lambda item: not item["owner_mentioned"])
        return result

    @staticmethod
    def around(messages: list[Json], anchors: list[Json], before: int, after: int) -> list[Json]:
        selected: dict[str, Json] = {}
        for anchor in anchors:
            topic = sorted((item for item in messages if item["thread_id"] == anchor["thread_id"]), key=key)
            position = next((index for index, item in enumerate(topic) if event_id(item) == event_id(anchor)), None)
            if position is not None:
                for item in topic[max(0, position - before):position + after + 1]:
                    selected[event_id(item)] = item
        return ordered(list(selected.values()))

    def open(self, identity: str, count: int, before: int, after: int, now: datetime) -> tuple[int, int]:
        messages = self.data(now)["groups"].get(identity, {}).get("messages", [])
        pending = sorted((item for item in messages if item["mention"] and not item["seen"]), key=key)
        if not pending:
            return 0, 0
        selected = self.around(messages, pending[-count:], before, after)
        self.windows[identity] = Window(deepcopy(selected))
        count = sum(item["mention"] and not item["seen"] for item in selected)
        return count, len(pending) - count

    def show(self, identity: str, items: list[Json], now: datetime) -> tuple[InboundEvent, ...]:
        window = self.windows[identity]
        messages = self.data(now)["groups"].get(identity, {}).get("messages", [])
        result = []
        previous: Json | None = None
        for item in ordered(items):
            if event_id(item) in window.shown:
                continue
            gap = False
            if previous is not None:
                gap = previous["thread_id"] != item["thread_id"] or any(
                    other["thread_id"] == item["thread_id"] and key(previous) < key(other) < key(item)
                    and event_id(other) not in window.shown for other in messages)
            raw: Json = {"label": str(item["message_id"]), "name": item["name"], "mention": item["mention"],
                         "own": item["own"], "gap": gap}
            if item.get("anonymous"):
                raw["anonymous"] = True
            if item["file_id"]:
                raw["media"] = [{"kind": "telegram_photo", "conversation_id": identity, "event_id": event_id(item),
                                 "file_id": item["file_id"], "group": True}]
            result.append(InboundEvent("telegram", event_id(item), "group", identity, item["author_id"], item["text"],
                                      key(item)[0], item.get("ref_id"), raw, is_group=True))
            window.shown.add(event_id(item))
            if item["mention"]:
                window.mentions[str(item["message_id"])] = deepcopy(item)
            previous = item
        return tuple(result)

    def initial(self, identity: str, now: datetime) -> tuple[InboundEvent, ...]:
        window = self.windows.get(identity)
        return self.show(identity, window.initial, now) if window is not None else ()

    def mention(self, identity: str, label: str) -> Json | None:
        window = self.windows.get(identity)
        return window.mentions.get(label) if window else None

    def read(self, identity: str, anchor: Json, before: int, after: int, now: datetime) -> tuple[InboundEvent, ...]:
        messages = self.data(now)["groups"].get(identity, {}).get("messages", [])
        return self.show(identity, self.around(messages, [anchor], before, after), now)

    def done(self, identity: str, now: datetime) -> None:
        if self.dry_run or identity not in self.windows:
            return
        data = deepcopy(self.data(now))
        group = data["groups"].get(identity)
        if group is not None:
            shown = self.windows[identity].shown
            for item in group["messages"]:
                if item["mention"] and event_id(item) in shown:
                    item["seen"] = True
            group["dropped"] = 0
            self.save(data)
        del self.windows[identity]

    def sent(self, identity: str, number: int, bot_id: str, text: str, images: list[str], anchor: Json, now: datetime) -> None:
        data = deepcopy(self.data(now))
        group = data["groups"][identity]
        item = {"message_id": number, "chat_id": group["chat_id"], "created_at": now.isoformat(),
                "author_id": bot_id, "name": "", "text": text + ("\n[image]" if images else ""),
                "file_id": None, "thread_id": anchor["thread_id"], "mention": False, "seen": True,
                "own": True, "ref_id": event_id(anchor)}
        if not any(event_id(old) == event_id(item) for old in group["messages"]):
            group["messages"].append(item)
        trim(data, now)
        self.save(data)
