"""Deterministic, network-free plugins shared by the CLI and test fixtures."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from datetime import datetime
from typing import Callable

from vessel.types import (
    BackoffSignal, ChatResult, Json, MemoryHit, PollResult, ReconcileResult, Scope, ToolCall, ToolResult, ToolSpec,
)


class FakeProvider:
    def __init__(self, script: list[ChatResult | Exception] | None = None, *, estimate: float = 0,
                 before_chat: Callable[[], None] | None = None) -> None:
        self.script = deque(script or [])
        self.estimate = estimate
        self.calls: list[tuple[list[Json], list[ToolSpec], int]] = []
        self.thinking_calls: list[str | None] = []
        self.before_chat = before_chat

    def estimate_max_cost(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        return self.estimate

    def chat(self, messages: list[Json], tools: list[ToolSpec], max_tokens: int, *,
             thinking: str | None = None) -> ChatResult:
        if self.before_chat:
            self.before_chat()
        self.calls.append((deepcopy(messages), list(tools), max_tokens))
        self.thinking_calls.append(thinking)
        result = self.script.popleft() if self.script else ChatResult()
        if isinstance(result, Exception):
            raise result
        return result


class FakeMemory:
    def __init__(self, contents: dict[str, str] | None = None, *, failures: int = 0,
                 unconfirmed: int = 0) -> None:
        self.contents = dict(contents or {})
        self.failures = failures
        self.unconfirmed = unconfirmed
        self.writes: list[tuple[str, str]] = []
        self.reads: list[str] = []

    def read(self, path: str) -> str | None:
        self.reads.append(path)
        return self.contents.get(path)

    def write(self, path: str, text: str) -> bool:
        self.writes.append((path, text))
        if self.failures:
            self.failures -= 1
            raise OSError("Simulated offline backend")
        if self.unconfirmed:
            self.unconfirmed -= 1
            return False
        self.contents[path] = text
        return True

    def search(self, query: str, prefixes: list[str]) -> list[MemoryHit]:
        return [MemoryHit(path, text) for path, text in sorted(self.contents.items())
                if any(path.startswith(prefix) for prefix in prefixes) and query.casefold() in text.casefold()]

    def list(self, prefix: str) -> list[str]:
        return sorted(path for path in self.contents if path.startswith(prefix))


class FakeAdapter:
    def __init__(self, name: str = "x", polls: list[PollResult | Exception] | None = None,
                 results: list[ToolResult | Exception] | None = None, *, write_price: float = 0,
                 read_price: float = 0, poll_price: float = 0,
                 signal: BackoffSignal | None = None,
                 streams: tuple[str, ...] = ("mentions", "dms"),
                 reconciliations: list[ReconcileResult | Exception] | None = None,
                 label: str | None = None, private_hint: str | None = None,
                 listing: list[Json] | None = None,
                 validation: Callable[[ToolCall], str | None] | None = None,
                 details: Callable[[ToolCall, Scope], Json] | None = None,
                 collector: Callable[[datetime], None] | None = None,
                 collect_minutes: float = 10, watch_minutes: float = 1) -> None:
        self.name = name
        self.label = label if label is not None else ("X" if name == "x" else name)
        self.private_hint = private_hint if private_hint is not None else (
            "X does not provide message counts, so you can read a few first." if name == "x" else "")
        self.streams = streams
        self.polls = deque(polls or [])
        self.results = deque(results or [])
        self.write_price = write_price
        self.read_price = read_price
        self.poll_price = poll_price
        self.signal = signal or BackoffSignal("unknown")
        self.polled: list[Json] = []
        self.executed: list[tuple[ToolCall, Scope]] = []
        self.data: Json = {}
        self.reconciliations = deque(reconciliations or [])
        self.reconciled: list[tuple[Json, datetime]] = []
        self.listing = deepcopy(listing)
        self.validation = validation
        self.collect_minutes = collect_minutes
        self.watch_minutes = watch_minutes
        self.collected: list[datetime] = []
        if listing is not None:
            def private_listing() -> list[Json]:
                assert self.listing is not None
                return deepcopy(self.listing)
            self.private_listing = private_listing
        if details is not None:
            self.attempt_details = details
        if collector is not None:
            def collect(now: datetime) -> None:
                self.collected.append(now)
                collector(now)
            self.collect = collect

    def validate(self, call: ToolCall) -> str | None:
        if self.validation is not None:
            return self.validation(call)
        if call.name == f"{self.name}_dm_open":
            note = call.arguments.get("note", "")
            if not isinstance(note, str) or len(note) > 500:
                return "Invalid conversation note (maximum 500 characters)"
        text = call.arguments.get("text", "")
        if call.name == "x_dm_reply" and isinstance(text, str) and len(text.encode("utf-8")) > 11000:
            return "X Chat text is too long (maximum 11000 UTF-8 bytes)"
        return None

    def poll(self, state: Json) -> PollResult:
        self.polled.append(deepcopy(state))
        result = self.polls.popleft() if self.polls else PollResult()
        if isinstance(result, Exception):
            raise result
        return result

    def public_tools(self) -> list[ToolSpec]:
        images = {"type": "array", "items": {"type": "string"}}
        text = {"type": "object", "properties": {"text": {"type": "string"}, "images": images}, "required": ["text"], "additionalProperties": False}
        targeted = {"type": "object", "properties": {"text": {"type": "string"}, "target_id": {"type": "string"}}, "required": ["target_id"], "additionalProperties": False}
        reply_parameters = {**targeted, "properties": {**targeted["properties"], "images": images}}
        return [ToolSpec(f"{self.name}_post", "Publish a post", text, writes=True, price_usd=self.write_price),
                *[ToolSpec(f"{self.name}_{action}", "Act on a known target", reply_parameters if action == "reply" else targeted,
                           writes=True, target_arg="target_id", price_usd=self.write_price)
                  for action in ("reply", "repost", "quote")],
                ToolSpec(f"{self.name}_timeline", "Read the timeline", price_usd=self.read_price),
                *([ToolSpec(f"{self.name}_dm_open", "Open a private conversation", {
                    "type": "object", "properties": {"conversation": {"type": "string"},
                    "count": {"type": "integer"}, "note": {"type": "string", "maxLength": 500}},
                    "required": ["conversation"], "additionalProperties": False})] if self.listing is not None else [])]

    def conversation_tools(self) -> list[ToolSpec]:
        return [ToolSpec(f"{self.name}_dm_reply", "Reply in this conversation",
                         {"type": "object", "properties": {"text": {"type": "string"},
                          "images": {"type": "array", "items": {"type": "string"}}}, "required": ["text"], "additionalProperties": False}, writes=True, price_usd=self.write_price),
                *([ToolSpec(f"{self.name}_dm_read_more", "Read earlier unread messages", {
                    "type": "object", "properties": {"count": {"type": "integer"}},
                    "additionalProperties": False})] if self.listing is not None else [])]

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = float("inf")) -> ToolResult:
        self.executed.append((deepcopy(call), deepcopy(scope)))
        result = self.results.popleft() if self.results else ToolResult({"ok": True})
        if isinstance(result, Exception):
            raise result
        return result

    def classify_error(self, err: Exception) -> BackoffSignal:
        return self.signal

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        self.reconciled.append((deepcopy(attempt), now))
        result = self.reconciliations.popleft() if self.reconciliations else ReconcileResult("unknown")
        if isinstance(result, Exception):
            raise result
        return result

    def price(self, call: ToolCall) -> float:
        if call.name == f"{self.name}_poll":
            return self.poll_price
        if call.name.endswith("_timeline"):
            return self.read_price
        return self.write_price

