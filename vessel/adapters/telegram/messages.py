"""Convert only human private messages, retaining a minimal media reference."""

from __future__ import annotations

from datetime import datetime, timezone
import unicodedata

from vessel.types import InboundEvent, Json


def numeric(value: object) -> str:
    if type(value) is not int or value <= 0:
        raise ValueError("Invalid Telegram numeric ID")
    return str(value)


def display_name(sender: Json) -> str:
    parts = [sender.get("first_name", ""), sender.get("last_name", "")]
    name = " ".join(part for part in parts if isinstance(part, str) and part)
    username = sender.get("username")
    if isinstance(username, str) and username:
        name += f" (@{username})"
    name = "".join(char for char in name if not unicodedata.category(char).startswith("C")
                   and char not in "\u2028\u2029")
    return " ".join(name.split())[:64]


def body(message: Json) -> str:
    text = message.get("text", message.get("caption", ""))
    if not isinstance(text, str):
        raise ValueError("Invalid Telegram text")
    placeholders: list[str] = []
    for field, label in (("voice", "voice message"), ("video", "video"),
                         ("video_note", "video message"), ("audio", "audio")):
        if field in message:
            value = message[field]
            duration = value.get("duration", 0) if isinstance(value, dict) else 0
            if type(duration) is not int or duration < 0:
                duration = 0
            placeholders.append(f"[{label}, {duration} s]")
    if "animation" in message:
        placeholders.append("[GIF]")
    if "sticker" in message:
        sticker = message["sticker"]
        emoji = sticker.get("emoji") if isinstance(sticker, dict) else None
        placeholders.append(f"[sticker {emoji}]" if isinstance(emoji, str) and emoji else "[sticker]")
    for field in ("document", "location", "contact", "poll"):
        if field in message and not (field == "document" and "animation" in message):
            placeholders.append("[file]" if field == "document" else f"[{field}]")
    if placeholders:
        return "\n".join(([text] if text else []) + placeholders)
    return text if text or message.get("photo") else "[unsupported message]"


def convert(message: Json) -> tuple[InboundEvent, str] | None:
    chat = message.get("chat")
    sender = message.get("from")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    if not isinstance(sender, dict) or sender.get("is_bot") is not False:
        return None
    conversation = numeric(chat["id"])
    author = numeric(sender["id"])
    # In a Bot API private chat the human's user ID is also the chat ID.
    if conversation != author:
        raise ValueError("Private Telegram participant does not match chat")
    event_id = conversation + ":" + numeric(message["message_id"])
    stamp = message["date"]
    if type(stamp) is not int:
        raise ValueError("Invalid Telegram date")
    text = body(message)
    ref_id = None
    reply = message.get("reply_to_message")
    if isinstance(reply, dict):
        ref_id = conversation + ":" + numeric(reply["message_id"])
        replied_by = reply.get("from", {})
        relation = "your message" if isinstance(replied_by, dict) and replied_by.get("is_bot") is True else "their own message"
        excerpt = body(reply)[:200]
        text = f'[replying to {relation}: "{excerpt}"]\n' + text
    media: list[Json] = []
    photos = message.get("photo")
    if photos:
        if not isinstance(photos, list) or any(not isinstance(photo, dict) for photo in photos):
            raise ValueError("Invalid Telegram photo")
        photo = max(photos, key=lambda item: int(item.get("width", 0)) * int(item.get("height", 0)))
        if not isinstance(photo.get("file_id"), str) or not photo["file_id"]:
            raise ValueError("Invalid Telegram photo file ID")
        media.append({"kind": "telegram_photo", "conversation_id": conversation,
                      "event_id": event_id, "file_id": photo["file_id"]})
    event = InboundEvent("telegram", event_id, "dm", conversation, author, text,
                         datetime.fromtimestamp(stamp, timezone.utc), ref_id, {"media": media} if media else {})
    return event, display_name(sender)
