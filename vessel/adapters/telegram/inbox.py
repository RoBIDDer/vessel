"""Local, atomic unread storage, separate from mirrored adapter state."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

from vessel.core.state import private_mode, write_json
from vessel.types import InboundEvent, Json, aware

log = logging.getLogger(__name__)
MAX_PER_CONVERSATION = 200
MAX_MESSAGES = 5000
MAX_CONTACTS = 5000


def event_data(event: InboundEvent) -> Json:
    return {**asdict(event), "created_at": event.created_at.isoformat()}


def event_from(data: Json) -> InboundEvent:
    return InboundEvent(**{**data, "created_at": aware(datetime.fromisoformat(data["created_at"]))})


def message_key(item: Json) -> tuple[datetime, int]:
    return aware(datetime.fromisoformat(item["created_at"])), int(item["event_id"].rsplit(":", 1)[1])


def load(path: Path, now: datetime, *, dry_run: bool) -> Json:
    empty: Json = {"offset": 0, "conversations": {}}
    if not path.exists():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or type(data.get("offset")) is not int or data["offset"] < 0
                or not isinstance(data.get("conversations"), dict)):
            raise ValueError
        for identity, conversation in data["conversations"].items():
            if (not isinstance(identity, str) or not identity.isascii() or not identity.isdigit()
                    or not isinstance(conversation, dict) or not isinstance(conversation.get("name"), str)
                    or type(conversation.get("dropped")) is not int or conversation["dropped"] < 0
                    or not isinstance(conversation.get("opened"), bool)
                    or not isinstance(conversation.get("messages"), list)):
                raise ValueError
            identities = set()
            for item in conversation["messages"]:
                event = event_from(item)
                if (event.platform != "telegram" or event.kind != "dm" or event.is_group
                        or event.conversation_id != identity or event.author_id != identity
                        or event.event_id != identity + ":" + str(int(event.event_id.rsplit(":", 1)[1]))
                        or event.event_id in identities):
                    raise ValueError
                identities.add(event.event_id)
        return data
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError, OverflowError):
        if not dry_run:
            stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
            destination = path.with_name(f"telegram_inbox.bad-{stamp}.json")
            os.replace(path, destination)
            private_mode(destination)
        log.info("action=telegram_inbox_invalid")
        return empty


def save(path: Path, data: Json, *, dry_run: bool) -> None:
    if not dry_run:
        write_json(path, data)


def trim(data: Json, owner: str | None) -> None:
    conversations = data["conversations"]
    for conversation in conversations.values():
        messages = conversation["messages"]
        messages.sort(key=message_key)
        excess = max(0, len(messages) - MAX_PER_CONVERSATION)
        if excess:
            del messages[:excess]
            conversation["dropped"] += excess
    total = sum(len(value["messages"]) for value in conversations.values())
    excess = total - MAX_MESSAGES
    if excess > 0:
        candidates = sorted(((identity == owner, message_key(item), identity, item["event_id"])
                             for identity, value in conversations.items() for item in value["messages"]))
        removed: dict[str, set[str]] = {}
        for _, _, identity, event_id in candidates[:excess]:
            removed.setdefault(identity, set()).add(event_id)
        for identity, event_ids in removed.items():
            conversation = conversations[identity]
            conversation["messages"] = [item for item in conversation["messages"] if item["event_id"] not in event_ids]
            conversation["dropped"] += len(event_ids)


def last_contact(value: Json) -> str:
    return max(value.get("last_in") or "", value.get("last_out") or "")


def trim_contacts(contacts: Json, owner: str | None) -> None:
    ordered = sorted(contacts, key=lambda identity: (identity == owner, last_contact(contacts[identity])), reverse=True)
    for identity in ordered[MAX_CONTACTS:]:
        del contacts[identity]
