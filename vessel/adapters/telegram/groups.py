"""Local group collection and transient message windows, never mirrored state."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
from typing import Callable, Collection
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


def unread(item: Json) -> bool:
    return not item["own"] and not item["seen"]


def ordered(items: list[Json]) -> list[Json]:
    return sorted(items, key=lambda item: (item["thread_id"] or 0, *key(item)))


def _reply_to_self(reply: Json, bot_id: str) -> bool:
    # Anonymous posts can also carry a placeholder user in "from".
    sender = reply.get("from")
    return (not isinstance(reply.get("sender_chat"), dict) and isinstance(sender, dict)
            and type(sender.get("id")) is int and str(sender["id"]) == bot_id)


def _anonymous_name(chat: Json) -> str:
    name = title(chat.get("title"))[:52]
    return f"{name} (anonymous)" if name else "(anonymous)"


def _author_label(name: str, is_bot: bool) -> str:
    if not is_bot:
        return name
    return f"{name} (bot)" if name else "bot"


def _reply_author(reply: Json) -> str:
    chat = reply.get("sender_chat")
    if isinstance(chat, dict):
        return _anonymous_name(chat)
    sender = reply.get("from")
    if isinstance(sender, dict):
        return _author_label(display_name(sender), sender.get("is_bot") is True)
    return ""


def _reply_prefix(number: str | int, text: str, *, own: bool, label: str) -> str:
    if own:
        target = f"your message {number}"
    else:
        target = f"{number} by {label}" if label else str(number)
    excerpt = " ".join(text.splitlines())[:100]
    return f'[replying to {target}: "{excerpt}"]\n'


def mentions(message: Json, bot_id: str, username: str) -> bool:
    reply = message.get("reply_to_message")
    if isinstance(reply, dict) and "forum_topic_created" not in reply and _reply_to_self(reply, bot_id):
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


def convert(message: Json, bot_id: str, username: str, *, allow_bots: bool = False) -> Json | None:
    if not CONTENT_FIELDS.intersection(message):
        return None  # Membership, pinning, renaming and topic service messages have no body.
    sender_chat = message.get("sender_chat")
    sender = message.get("from")
    is_bot = False
    if isinstance(sender_chat, dict):
        identity = sender_chat.get("id")
        if type(identity) is not int or not identity:
            raise ValueError("Invalid Telegram sender chat")
        author, name = str(abs(identity)), _anonymous_name(sender_chat)
    elif isinstance(sender, dict) and type(sender.get("is_bot")) is bool:
        is_bot = sender["is_bot"]
        if is_bot and not allow_bots:
            return None
        author = numeric(sender["id"])
        if author == bot_id:
            return None
        name = display_name(sender)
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
        own = _reply_to_self(reply, bot_id)
        label = "" if own else _reply_author(reply)
        text = _reply_prefix(number, body(reply), own=own, label=label) + text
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
            "anonymous": isinstance(sender_chat, dict), "bot": is_bot}


def empty() -> Json:
    return {"groups": {}, "aliases": {}, "seen": {}}


def valid_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"-[1-9][0-9]*", value) is not None


def validate_recent(recent: object) -> None:
    if (not isinstance(recent, list) or len(recent) > 100
            or any(not isinstance(identity, str) or not re.fullmatch(r"-[1-9][0-9]*:[1-9][0-9]*", identity)
                   for identity in recent)):
        raise ValueError("Invalid Telegram recent messages")


def validate_group(group: object) -> Json:
    if (not isinstance(group, dict) or not isinstance(group["name"], str) or not valid_id(group["chat_id"])
            or type(group["dropped"]) is not int or group["dropped"] < 0 or not isinstance(group["messages"], list)):
        raise ValueError("Invalid Telegram group")
    validate_recent(group.setdefault("recent", []))
    ids: set[str] = set()
    for item in group["messages"]:
        if (not isinstance(item, dict) or type(item["message_id"]) is not int or item["message_id"] <= 0
                or not valid_id(item["chat_id"])
                or not isinstance(item["author_id"], str) or not re.fullmatch(r"[1-9][0-9]*", item["author_id"])
                or any(not isinstance(item[name], str) for name in ("name", "text"))
                or any(type(item[name]) is not bool for name in ("mention", "seen", "own"))
                or type(item.get("anonymous", False)) is not bool
                or type(item.get("bot", False)) is not bool
                or (item["file_id"] is not None and not isinstance(item["file_id"], str))
                or (item["thread_id"] is not None and (type(item["thread_id"]) is not int or item["thread_id"] <= 0))
                or (item.get("ref_id") is not None and not isinstance(item["ref_id"], str))
                or event_id(item) in ids):
            raise ValueError("Invalid Telegram group message")
        key(item)
        ids.add(event_id(item))
    return group


def validate_index(data: object) -> Json:
    if not isinstance(data, dict) or any(not isinstance(data.get(name), dict) for name in ("aliases", "seen")):
        raise ValueError("Invalid Telegram group index")
    for actual, canonical in data["aliases"].items():
        if not valid_id(actual) or not valid_id(canonical):
            raise ValueError("Invalid Telegram group alias")
    for identity, seen in data["seen"].items():
        if not valid_id(identity) or not isinstance(seen, dict) or not isinstance(seen["name"], str):
            raise ValueError("Invalid Telegram seen group")
        aware(datetime.fromisoformat(seen["at"]))
    if "groups" in data:
        if not isinstance(data["groups"], dict) or any(not valid_id(identity) for identity in data["groups"]):
            raise ValueError("Invalid legacy Telegram groups")
        for group in data["groups"].values():
            validate_group(group)
        validate_recent(data.get("recent", []))
    return data


def read_file(path: Path, now: datetime, validator: Callable[[object], Json], *,
              dry_run: bool, readonly: bool) -> Json | None:
    if not path.exists():
        return None
    try:
        return validator(json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError):
        if not dry_run and not readonly:
            stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
            destination = path.with_name(f"{path.stem}.bad-{stamp}.json")
            os.replace(path, destination)
            private_mode(destination)
        if not readonly:
            log.info("action=telegram_groups_invalid")
        return None
    except OSError:
        if readonly:
            return None
        raise


def write_group(path: Path, value: Json) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        if os.name != "nt":
            raise
    write_json(path, value)


def load(path: Path, now: datetime, *, dry_run: bool, readonly: bool = False) -> Json:
    index = read_file(path, now, validate_index, dry_run=dry_run, readonly=readonly) or {}
    data = {"groups": {}, "aliases": index.get("aliases", {}), "seen": index.get("seen", {})}
    directory = path.parent / "telegram_groups"
    existing: set[str] = set()
    if directory.is_dir():
        for file in sorted(directory.iterdir()):
            if file.suffix != ".json" or not valid_id(file.stem) or not file.is_file():
                continue
            existing.add(file.stem)
            group = read_file(file, now, validate_group, dry_run=dry_run, readonly=readonly)
            if group is not None:
                data["groups"][file.stem] = group
    if "groups" in index:
        # Existing files always win, including a corrupt file that was just isolated.
        recents: dict[str, list[str]] = {}
        for number in index.get("recent", []):
            actual = number.split(":", 1)[0]
            identity = actual if actual in index["groups"] else data["aliases"].get(actual, actual)
            recents.setdefault(identity, []).append(number)
        for identity, group in index["groups"].items():
            if identity in existing:
                continue
            group["recent"] = recents.get(identity, [])
            data["groups"][identity] = group
            if not dry_run and not readonly:
                write_group(directory / f"{identity}.json", group)
        if not dry_run and not readonly:
            write_json(path, {"aliases": data["aliases"], "seen": data["seen"]})
    return data


def trim(data: Json, now: datetime, *, blocked: Collection[str] = (), windows: Collection[str] = ()) -> None:
    for identity, group in list(data["groups"].items()):
        if identity in blocked or group["chat_id"] in blocked:
            del data["groups"][identity]
            continue
        messages = sorted(group["messages"], key=key)
        recent = [item for item in messages if key(item)[0] >= now - MAX_AGE][-MAX_MESSAGES:]
        if recent != group["messages"]:
            retained = {event_id(item) for item in recent}
            group = {**group, "messages": recent, "dropped": group["dropped"] + sum(
                item["mention"] and not item["seen"] for item in messages if event_id(item) not in retained)}
            data["groups"][identity] = group
        if not recent and not group["dropped"] and group["chat_id"] == identity and identity not in windows:
            del data["groups"][identity]
    seen = data["seen"]
    for identity in list(seen):
        if identity in blocked or data["aliases"].get(identity, identity) in blocked:
            del seen[identity]
    for identity in sorted(reversed(seen), key=lambda identity: aware(datetime.fromisoformat(seen[identity]["at"])), reverse=True)[MAX_SEEN:]:
        del seen[identity]


def check(client: TelegramClient, configured: list[str] | str, path: Path, me: object,
          blocked: list[str] | None = None, *, allow_bots: bool = False) -> tuple[bool, list[str]]:
    """Read-only diagnostics; never collect or quarantine local messages."""
    data = load(path, datetime.now(timezone.utc), dry_run=True, readonly=True)
    store = GroupStore(path, configured, blocked, allow_bots=allow_bots)
    store._data = data
    all_groups = configured == "all"
    lines: list[str] = ["Telegram groups: all"] if all_groups else []
    passed, non_admin = True, False
    bot_id = me.get("id") if isinstance(me, dict) else None
    identities = [identity for identity in data["groups"] if store.allows(identity)] if all_groups else [
        identity for identity in configured if store.allows(identity)]
    if all_groups:
        identities.sort(key=lambda identity: max((key(item)[0] for item in data["groups"][identity]["messages"]),
                                                default=datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
        identities = identities[:20]
        if not isinstance(me, dict) or me.get("can_join_groups") is not True:
            lines.append("Telegram: the bot cannot be added to groups. Send /setjoingroups to @BotFather and choose Enable.")
    for identity in identities:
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
    if non_admin or (all_groups and not identities):
        if isinstance(me, dict) and me.get("can_read_all_group_messages") is not True:
            lines.append("Telegram: privacy mode is on, so most group messages cannot be collected. "
                         "Send /setprivacy to @BotFather, choose Disable, then remove the bot from the group and add it again.")
        if allow_bots:
            lines.append("Telegram: to receive messages from other bots in groups, enable Bot-to-Bot Communication "
                         "in @BotFather, disable privacy mode and make this bot a group administrator.")
    for identity, seen in data["seen"].items():
        if not all_groups and not store.blocked(identity, data) and store.canonical(identity, data) is None:
            lines.append(f'Telegram: also seen in group {identity} "{client.clean(title(seen["name"]))}" '
                         "(not in adapters.telegram.groups)")
    return passed or all_groups, lines


@dataclass
class Window:
    initial: list[Json]
    shown: set[str] = field(default_factory=set)
    messages: dict[str, Json] = field(default_factory=dict)

    @property
    def thread_id(self) -> int | None:
        topics = {item["thread_id"] for item in self.messages.values()}
        return topics.pop() if len(topics) == 1 else None


class GroupStore:
    def __init__(self, path: Path, configured: list[str] | str, blocked: list[str] | None = None, *,
                 allow_bots: bool = False) -> None:
        self.path = path
        self.allow_bots = bool(allow_bots)
        self.all_groups = configured == "all"
        self.configured = tuple(configured) if isinstance(configured, list) else ()
        self.blocked_groups = frozenset(blocked or [])
        self.enabled = self.all_groups or bool(self.configured)
        self.dry_run = False
        self._data: Json | None = None
        self._saved_groups: dict[str, Json] = {}
        self._saved_index: Json | None = {"aliases": {}, "seen": {}}
        self.windows: dict[str, Window] = {}

    def group_path(self, identity: str) -> Path:
        return self.path.parent / "telegram_groups" / f"{identity}.json"

    def data(self, now: datetime) -> Json:
        if self._data is None:
            self._data = load(self.path, now, dry_run=self.dry_run)
            self._saved_groups = dict(self._data["groups"])
            self._saved_index = (deepcopy({name: self._data[name] for name in ("aliases", "seen")})
                                 if self.path.exists() or not self._saved_groups else None)
        return self._data

    def fork(self, now: datetime) -> Json:
        """Share immutable group bodies until an operation actually changes one."""
        return {name: dict(value) for name, value in self.data(now).items()}

    def edit(self, data: Json, identity: str, actual: str | None = None) -> Json:
        group = data["groups"].get(identity)
        if group is None:
            group = {"name": "", "chat_id": actual or identity, "messages": [], "dropped": 0, "recent": []}
            data["groups"][identity] = group
        elif self._data is not None and group is self._data["groups"].get(identity):
            group = deepcopy(group)
            data["groups"][identity] = group
        return group

    def save(self, value: Json) -> None:
        changed = {identity: group for identity, group in value["groups"].items()
                   if identity not in self._saved_groups or group != self._saved_groups[identity]}
        removed = self._saved_groups.keys() - value["groups"].keys()
        index = {name: value[name] for name in ("aliases", "seen")}
        try:
            if not self.dry_run:
                for identity, group in changed.items():
                    write_group(self.group_path(identity), group)
                for identity in sorted(removed):
                    self.group_path(identity).unlink(missing_ok=True)
                if changed or removed or index != self._saved_index:
                    write_json(self.path, index)
        except OSError:
            # Some group files may already be durable. Reload before replay so their
            # recent IDs and dropped counts, rather than the failed transaction, win.
            self._data = None
            raise
        self._data = value
        self._saved_groups = dict(value["groups"])
        self._saved_index = deepcopy(index)

    def blocked(self, actual: str, data: Json) -> bool:
        identity = actual if actual in self.configured else data["aliases"].get(actual, actual)
        return actual in self.blocked_groups or identity in self.blocked_groups

    def allows(self, identity: str) -> bool:
        data = self.data(datetime.now(timezone.utc))
        group = data["groups"].get(identity)
        return (self.enabled and not self.blocked(identity, data)
                and (group is None or group["chat_id"] not in self.blocked_groups)
                and (identity in data["groups"] if self.all_groups else identity in self.configured))

    def canonical(self, actual: str, data: Json) -> str | None:
        identity = actual if actual in self.configured else data["aliases"].get(actual, actual)
        if actual in self.blocked_groups or identity in self.blocked_groups:
            return None
        return identity if self.all_groups or identity in self.configured else None

    def migrate(self, data: Json, identity: str, actual: str, *, clear: bool = True) -> bool:
        if (self.blocked(identity, data) or self.blocked(actual, data)
                or (actual != identity and (actual in data["groups"] if self.all_groups else actual in self.configured))):
            return False
        previous = data["groups"].get(identity)
        changed = previous is None or actual != previous["chat_id"]
        group = self.edit(data, identity) if changed else previous
        # Always repair the alias, including replay after only the group file landed.
        data["aliases"][actual] = identity
        data["seen"].pop(actual, None)
        if changed:
            group["chat_id"] = actual
        if changed and clear:
            group["dropped"] += sum(item["mention"] and not item["seen"] for item in group["messages"])
            group["messages"] = []
        return True

    def receive(self, data: Json, message: Json, now: datetime, bot_id: str, username: str) -> None:
        chat = message["chat"]
        actual = group_id(chat["id"])
        if self.blocked(actual, data):
            return
        identity = self.canonical(actual, data)
        if "migrate_from_chat_id" in message:
            previous = group_id(message["migrate_from_chat_id"])
            if self.blocked(previous, data):
                return
            original = self.canonical(previous, data)
            if original is not None:
                if self.migrate(data, original, actual):
                    if data["groups"][original]["name"] != title(chat.get("title")):
                        self.edit(data, original)["name"] = title(chat.get("title"))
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
        item = convert(message, bot_id, username, allow_bots=self.allow_bots)
        group = data["groups"].get(identity)
        name = title(chat.get("title"))
        if group is None or group["name"] != name:
            group = self.edit(data, identity, actual)
            group["name"] = name
        if item is not None:
            number = event_id(item)
            # One getUpdates page has at most 100 entries. Retain body-free IDs even
            # when trimming removes its messages before the inbox offset is saved.
            recent = [old for old in group["recent"] if old != number][-99:] + [number]
            append = number not in group["recent"] and not any(event_id(old) == number for old in group["messages"])
            if append or recent != group["recent"]:
                group = self.edit(data, identity)
                group["recent"] = recent
            if append:
                group["messages"].append(item)

    def trim(self, data: Json, now: datetime) -> None:
        trim(data, now, blocked=self.blocked_groups, windows=self.windows)

    def allowed_ids(self, now: datetime) -> list[str]:
        data = self.data(now)
        identities = data["groups"] if self.all_groups else self.configured
        return [identity for identity in identities if self.allows(identity)]

    def listing(self, now: datetime, owner: str | None, muted_groups: Collection[str] = ()) -> list[Json]:
        data = self.data(now)
        result = []
        for identity in self.allowed_ids(now):
            group = data["groups"].get(identity)
            if not group:
                continue
            pending = [item for item in group["messages"] if unread(item)]
            if not pending:
                continue
            tagged = [item for item in pending if item["mention"]]
            from_owner = [item for item in pending if item["author_id"] == owner
                          and not item.get("anonymous") and not item.get("bot")]
            result.append({"conversation": identity, "title": title(group["name"]), "unread": len(pending),
                "mentions": len(tagged), "newest_at": max(pending, key=key)["created_at"],
                "newest_mention_at": max(tagged, key=key)["created_at"] if tagged else None,
                "muted": identity in muted_groups, "dropped": group["dropped"],
                "owner_mentioned": any(item["mention"] for item in from_owner), "owner_active": bool(from_owner)})
        result.sort(key=lambda item: (item["owner_mentioned"], item["owner_active"],
                    item["mentions"] > 0 or not item["muted"], aware(datetime.fromisoformat(item["newest_at"]))),
                    reverse=True)
        return result

    def known(self, now: datetime, muted_groups: Collection[str] = ()) -> list[Json]:
        data = self.data(now)
        result = []
        for identity in self.allowed_ids(now):
            group = data["groups"].get(identity, {})
            messages = group.get("messages", [])
            pending = [item for item in messages if unread(item)]
            result.append({"conversation": identity, "title": title(group.get("name", "")),
                "muted": identity in muted_groups, "unread": len(pending),
                "mentions": sum(item["mention"] for item in pending),
                "last_message_at": max(messages, key=key)["created_at"] if messages else None})
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        result.sort(key=lambda item: aware(datetime.fromisoformat(item["last_message_at"]))
                    if item["last_message_at"] else oldest, reverse=True)
        return result[:50]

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

    def open(self, identity: str, count: int = 20, mentions: int = 5, before: int = 10, after: int = 10,
             now: datetime | None = None) -> Json | None:
        data = self.data(now or datetime.now(timezone.utc))
        if not self.allows(identity):
            return None
        messages = sorted(data["groups"].get(identity, {}).get("messages", []), key=key)
        pending = [item for item in messages if unread(item)]
        tagged = [item for item in pending if item["mention"]]
        merged = {event_id(item): item for item in messages[-count:]} if count else {}
        for item in self.around(messages, tagged[-mentions:], before, after):
            merged[event_id(item)] = item
        selected = ordered(list(merged.values()))
        self.windows[identity] = Window(deepcopy(selected))
        included = sum(event_id(item) in merged for item in tagged)
        return {"shown_messages": len(selected), "unread_remaining": sum(event_id(item) not in merged for item in pending),
                "mentions": included, "earlier_mentions": len(tagged) - included}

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
            if item.get("bot"):
                raw["bot"] = True
            if item["file_id"]:
                raw["media"] = [{"kind": "telegram_photo", "conversation_id": identity, "event_id": event_id(item),
                                 "file_id": item["file_id"], "group": True}]
            result.append(InboundEvent("telegram", event_id(item), "group", identity, item["author_id"], item["text"],
                                      key(item)[0], item.get("ref_id"), raw, is_group=True))
            window.shown.add(event_id(item))
            window.messages[str(item["message_id"])] = deepcopy(item)
            previous = item
        return tuple(result)

    def initial(self, identity: str, now: datetime) -> tuple[InboundEvent, ...]:
        if not self.allows(identity):
            return ()
        window = self.windows.get(identity)
        return self.show(identity, window.initial, now) if window is not None else ()

    def message(self, identity: str, label: str) -> Json | None:
        if not self.allows(identity):
            return None
        window = self.windows.get(identity)
        return window.messages.get(label) if window else None

    def read(self, identity: str, anchor: Json, before: int, after: int, now: datetime) -> tuple[InboundEvent, ...]:
        if not self.allows(identity):
            return ()
        messages = self.data(now)["groups"].get(identity, {}).get("messages", [])
        return self.show(identity, self.around(messages, [anchor], before, after), now)

    def done(self, identity: str, now: datetime) -> None:
        if identity not in self.windows:
            return
        if self.dry_run:
            del self.windows[identity]
            return
        data = self.fork(now)
        group = data["groups"].get(identity)
        shown = self.windows[identity].shown
        if self.allows(identity) and group is not None and (group["dropped"] or any(
                unread(item) and event_id(item) in shown for item in group["messages"])):
            group = self.edit(data, identity)
            for item in group["messages"]:
                if unread(item) and event_id(item) in shown:
                    item["seen"] = True
            group["dropped"] = 0
            self.save(data)
        del self.windows[identity]

    def sent(self, identity: str, number: int, bot_id: str, text: str, images: list[str], anchor: Json | None,
             now: datetime, *, thread_id: int | None = None) -> None:
        if not self.allows(identity):
            return
        data = self.fork(now)
        group = self.edit(data, identity, identity)
        prefix = ""
        if anchor is not None:
            anchor_body = anchor["text"]
            if anchor_body.startswith("[replying to ") and "\n" in anchor_body:
                anchor_body = anchor_body.split("\n", 1)[1]
            label = _author_label(anchor.get("name", ""), anchor.get("bot", False))
            prefix = _reply_prefix(anchor["message_id"], anchor_body, own=anchor.get("own", False), label=label)
        item = {"message_id": number, "chat_id": group["chat_id"], "created_at": now.isoformat(),
                "author_id": bot_id, "name": "", "text": prefix + text + ("\n[image]" if images else ""),
                "file_id": None, "thread_id": anchor["thread_id"] if anchor is not None else thread_id,
                "mention": False, "seen": True, "own": True, "ref_id": event_id(anchor) if anchor is not None else None}
        if not any(event_id(old) == event_id(item) for old in group["messages"]):
            group["messages"].append(item)
        self.trim(data, now)
        self.save(data)
