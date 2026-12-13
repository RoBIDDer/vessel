"""Minimal Telegram event conversion and unsupported-media placeholders."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tests.fakes.telegram import PERSON, message
from vessel.adapters.telegram.messages import convert, display_name


def test_text_caption_photo_largest_size_and_minimal_event_fields() -> None:
    item = message(10)
    item.pop("text")
    item.update(caption="Example caption", photo=[{"file_id": "small", "width": 30, "height": 20},
        {"file_id": "largest", "width": 200, "height": 100}, {"file_id": "middle", "width": 50, "height": 50}],
        extra_private_metadata="must not persist")
    event, name = convert(item)
    assert event.platform == "telegram" and event.kind == "dm" and not event.is_group
    assert (event.conversation_id, event.author_id, event.event_id) == (PERSON, PERSON, PERSON + ":10")
    assert event.created_at == datetime.fromtimestamp(item["date"], timezone.utc)
    assert event.text == "Example caption" and event.ref_id is None
    assert event.raw == {"media": [{"kind": "telegram_photo", "conversation_id": PERSON,
                                  "event_id": PERSON + ":10", "file_id": "largest"}]}
    assert name == "Example Person (@example_person)"
    assert convert(message())[0].text == "private-body-1"


@pytest.mark.parametrize("bot,relation", [(True, "your message"), (False, "their own message")])
def test_replied_to_context_is_bounded_and_ref_id_uses_same_chat(bot: bool, relation: str) -> None:
    reply = message(1, text="a" * 300, **{"from": {"id": 2000000, "is_bot": bot}})
    event, _ = convert(message(2, reply_to_message=reply))
    assert event.ref_id == PERSON + ":1"
    assert event.text == f'[replying to {relation}: "' + "a" * 200 + '"]\nprivate-body-2'
    reply.pop("text")
    reply["voice"] = {"duration": 12}
    assert '[voice message, 12 s]' in convert(message(2, reply_to_message=reply))[0].text


@pytest.mark.parametrize("fields,expected", [
    ({"voice": {"duration": 12}}, "[voice message, 12 s]"),
    ({"video": {"duration": 30}}, "[video, 30 s]"),
    ({"video_note": {"duration": 8}}, "[video message, 8 s]"),
    ({"audio": {"duration": 200}}, "[audio, 200 s]"),
    ({"animation": {"file_id": "private"}, "document": {}}, "[GIF]"),
    ({"sticker": {"emoji": "😀", "file_id": "private"}}, "[sticker 😀]"),
    ({"sticker": {"file_id": "private"}}, "[sticker]"),
    ({"document": {"file_name": "private"}}, "[file]"),
    ({"location": {"latitude": 1, "longitude": 2}}, "[location]"),
    ({"contact": {"phone_number": "private"}}, "[contact]"),
    ({"poll": {"question": "private"}}, "[poll]"),
    ({"unknown": {"value": "private"}}, "[unsupported message]"),
])
def test_every_unsupported_kind_keeps_only_placeholder(fields: dict, expected: str) -> None:
    item = message(**fields)
    item.pop("text")
    event, _ = convert(item)
    assert event.text == expected and event.raw == {}


def test_caption_is_kept_alongside_placeholder_and_name_is_cleaned() -> None:
    item = message(caption="watch later", video={"duration": 30})
    item.pop("text")
    assert convert(item)[0].text == "watch later\n[video, 30 s]"
    assert display_name({"first_name": "A\n\r\x00", "last_name": " B\u202e", "username": "example\u2028"}) == "A B (@example)"
    assert len(display_name({"first_name": "a" * 100, "username": "example"})) == 64


@pytest.mark.parametrize("chat_type,is_bot", [("group", False), ("supergroup", False), ("channel", False), ("private", True)])
def test_nonprivate_and_bot_messages_are_ignored(chat_type: str, is_bot: bool) -> None:
    item = message(chat={"id": 2000002, "type": chat_type}, **{"from": {"id": 2000002, "is_bot": is_bot}})
    assert convert(item) is None
