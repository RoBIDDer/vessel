"""Deterministic Bot API routing for offline group lifecycle tests."""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Callable

from tests.conftest import NOW
from tests.fakes.groups import GROUP
from tests.fakes.telegram import PERSON, PNG, TOKEN, message, ok, settings
from tests.fakes.transport import FakeTransport
from vessel.adapters.telegram import TelegramAdapter
from vessel.http import HttpResponse
from vessel.types import Json

BOT_ID = "2000000"
BOT = {"id": int(BOT_ID), "username": "example_bot", "is_bot": True, "can_read_all_group_messages": True}
OTHER_GROUP = "-1001234567891"
NEW_GROUP = "-1001234567892"


def group_message(identity: int = 1, *, group: str = GROUP, mention: bool = True,
                  thread: int | None = None, person: str = PERSON, **overrides: object) -> Json:
    text = "@example_bot group-body-marker" if mention else f"group-context-{identity}"
    result = message(identity, person=person, chat={"id": int(group), "type": "supergroup", "title": "Book club"},
                     text=text, entities=[{"type": "mention", "offset": 0, "length": 12}] if mention else [])
    if thread is not None:
        result.update(is_topic_message=True, message_thread_id=thread)
    result.update(overrides)
    return result


class GroupTransport(FakeTransport):
    def __init__(self, pages: list[list[Json]] | None = None) -> None:
        super().__init__([])
        self.pages = deque(pages or [])
        self.results: dict[str, deque[HttpResponse | Exception]] = {}
        self.next_message = 6000
        self.before_request: Callable[[str, bytes | None], None] | None = None

    def queue(self, method: str, *results: HttpResponse | Exception) -> None:
        self.results.setdefault(method, deque()).extend(results)

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        name = "download" if "/file/bot" in url else url.rsplit("/", 1)[1]
        if self.before_request:
            self.before_request(name, body)
        if self.results.get(name):
            result = self.results[name].popleft()
        elif name == "getUpdates":
            result = ok(self.pages.popleft() if self.pages else [])
        elif name == "getMe":
            result = ok(BOT)
        elif name == "getWebhookInfo":
            result = ok({"url": ""})
        elif name == "getChat":
            result = ok({"title": "Book club"})
        elif name == "getChatMember":
            result = ok({"status": "member"})
        elif name == "getFile":
            result = ok({"file_path": "photos/example.png"})
        elif name == "download":
            result = HttpResponse(200, {}, PNG)
        elif name in {"sendMessage", "sendPhoto", "sendMediaGroup"}:
            self.next_message += 1
            result = ok([{"message_id": self.next_message}, {"message_id": self.next_message + 1}]
                        if name == "sendMediaGroup" else {"message_id": self.next_message})
        else:
            raise AssertionError("Unexpected Telegram method")
        self.responses.append(result)
        return super().request(method, url, headers, body, timeout)


def group_adapter(path: Path, transport: GroupTransport, *, configured: list[str] | str | None = None,
                  blocked: list[str] | None = None) -> TelegramAdapter:
    return TelegramAdapter(settings(groups=[GROUP] if configured is None else configured, blocked_groups=blocked or []), path, TOKEN, transport,
                           clock=lambda: NOW, media_source=lambda identity: (PNG, "image/png"))
