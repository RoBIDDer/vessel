"""Offline group adapter with an explicit opened-context handoff."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

from tests.fakes import FakeAdapter
from vessel.types import FetchedImage, InboundEvent, Json, OpenedConversation, Scope, ToolCall, ToolResult, ToolSpec

GROUP = "-1001234567890"
AUTHOR = "2000002"
OWNER = "2000001"
STAMP = datetime(2026, 12, 4, 6, tzinfo=timezone.utc)
PNG = b"\x89PNG\r\n\x1a\nfictional group photo"
ALIASES = {"recipient", "recipient_id", "conversation_id", "user_id", "target", "target_id", "to"}


def group_event(label: str = "5127", *, conversation: str = GROUP, platform: str = "telegram",
                text: str = "group-body-marker", author: str = AUTHOR, at: datetime = STAMP,
                mention: bool = True, own: bool = False, raw: Json | None = None) -> InboundEvent:
    return InboundEvent(platform, f"{conversation}:{label}", "group", conversation, author, text, at,
                        raw={"label": label, "name": "Sam", "mention": mention, "own": own, **(raw or {})},
                        is_group=True)


class GroupAdapter(FakeAdapter):
    def __init__(self, name: str = "telegram", *, enabled: bool = True,
                 messages: dict[str, tuple[InboundEvent, ...] | Exception] | None = None) -> None:
        super().__init__(name, listing=[])
        self.enabled = enabled
        self.messages = messages if messages is not None else {GROUP: (group_event(platform=name),)}
        self.read_events: tuple[InboundEvent, ...] = ()
        self.completed: list[Scope] = []
        self.requested: list[Scope] = []
        self.fetched: list[Json] = []
        self.can_reconcile = False

    def public_tools(self) -> list[ToolSpec]:
        return [*super().public_tools(), *([ToolSpec(f"{self.name}_group_open", "Open a group", {
            "type": "object", "properties": {"group": {"type": "string"}, "note": {"type": "string"}},
            "required": ["group"]})] if self.enabled else [])]

    def group_tools(self) -> list[ToolSpec]:
        if not self.enabled:
            return []
        properties = {"reply_to": {"type": "string"}, "text": {"type": "string"},
                      **{alias: {"type": "string"} for alias in ALIASES}}
        return [ToolSpec(f"{self.name}_group_reply", "Post or reply in a group", {
                    "type": "object", "properties": properties, "required": sorted(ALIASES)}, writes=True),
                ToolSpec(f"{self.name}_group_read", "Read around a group message", {
                    "type": "object", "properties": {"message": {"type": "string"}, "before": {"type": "integer"},
                    "after": {"type": "integer"}}, "required": ["message", "before", "after"]})]

    def group_listing(self) -> list[Json]:
        return [{"conversation": conversation, "title": 'Book "club"', "mentions": 1,
                 "newest_at": STAMP.isoformat(), "owner_mentioned": True}
                for conversation in self.messages]

    def group_messages(self, scope: Scope) -> tuple[InboundEvent, ...]:
        self.requested.append(deepcopy(scope))
        result = self.messages.get(scope.conversation_id, ())
        if isinstance(result, Exception):
            raise result
        return result

    def conversation_done(self, scope: Scope) -> None:
        self.completed.append(deepcopy(scope))

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = float("inf")) -> ToolResult:
        if call.name == f"{self.name}_group_open":
            self.executed.append((deepcopy(call), deepcopy(scope)))
            return ToolResult({"opened": True}, opened=(OpenedConversation(
                call.arguments["group"], "", call.arguments.get("note"), kind="group"),))
        if call.name == f"{self.name}_group_read":
            self.executed.append((deepcopy(call), deepcopy(scope)))
            return ToolResult({"read": len(self.read_events)}, events=self.read_events)
        result = super().execute(call, scope, max_cost=max_cost)
        if call.name == f"{self.name}_group_reply" and not result.error:
            previous = self.messages.get(scope.conversation_id, ())
            assert isinstance(previous, tuple)
            self.messages[scope.conversation_id] = (*previous, group_event(str(6000 + len(previous)),
                conversation=scope.conversation_id, platform=self.name, text=call.arguments["text"],
                own=True, mention=False))
        return result

    def fetch_image(self, source: Json, *, original: bool) -> FetchedImage:
        self.fetched.append(deepcopy(source))
        return FetchedImage(PNG, "image/png", "photo")
