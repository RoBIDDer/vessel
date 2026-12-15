"""Browser-first public and private X operations with optional API fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
from typing import Callable

from vessel.adapters.x.adapter import XAdapter
from vessel.adapters.x.browser_adapter import XBrowserAdapter
from vessel.adapters.x.browser_chat import check_scope
from vessel.adapters.x.chat import canonical_conversation
from vessel.adapters.x.client import XError
from vessel.browser.types import BrowserError
from vessel.types import (
    BackoffSignal, FetchedImage, InboundEvent, Json, PollResult, ReconcileResult, Scope, ToolCall,
    ToolResult, ToolSpec, aware,
)

log = logging.getLogger(__name__)
_CHANNEL_ERRORS = {"auth", "challenge", "rate_limited", "unavailable", "timeout", "unparsable"}
_BROWSER_ONLY = {"x_like", "x_follow"}
_PUBLIC_WRITES = {"x_post", "x_reply", "x_repost"} | _BROWSER_ONLY


class XHybridAdapter:
    name = "x"
    label = "X"
    can_reconcile = True
    private_hint = XAdapter.private_hint

    def __init__(self, browser: XBrowserAdapter, api: XAdapter) -> None:
        if browser.account_id != api.account_id:
            raise ValueError("X browser and API accounts must match")
        self.browser = browser
        self.api = api
        self.streams = ("mentions", "dms") if browser.chat is not None or api.chat is not None else ("mentions",)
        self.data = {**api.data, **browser.data}
        self.watch_minutes = browser.watch_minutes
        self.dry_run = browser.dry_run
        self.owner_id = browser.owner_id
        self.media_source = browser.media_source or api.media_source
        self.media_checkpoint = browser.media_checkpoint or api.media_checkpoint

    @property
    def watch_minutes(self) -> float:
        return self.browser.watch_minutes

    @watch_minutes.setter
    def watch_minutes(self, value: float) -> None:
        self.browser.watch_minutes = self.api.watch_minutes = value

    @property
    def clock(self) -> Callable[[], datetime]:
        return self.browser.clock

    @clock.setter
    def clock(self, value: Callable[[], datetime]) -> None:
        self.browser.clock = value

    @property
    def data(self) -> Json:
        return self.browser.data

    @data.setter
    def data(self, value: Json) -> None:
        self.browser.data = self.api.data = value

    @property
    def dry_run(self) -> bool:
        return self.browser.dry_run

    @dry_run.setter
    def dry_run(self, value: bool) -> None:
        self.browser.dry_run = self.api.dry_run = value

    @property
    def owner_id(self) -> str | None:
        return self.browser.owner_id

    @owner_id.setter
    def owner_id(self, value: str | None) -> None:
        self.browser.owner_id = self.api.owner_id = value

    @property
    def media_source(self) -> Callable[[str], tuple[bytes, str]] | None:
        return self.browser.media_source

    @media_source.setter
    def media_source(self, value: Callable[[str], tuple[bytes, str]] | None) -> None:
        self.browser.media_source = self.api.media_source = value

    @property
    def media_checkpoint(self) -> Callable[[], None] | None:
        return self.browser.media_checkpoint

    @media_checkpoint.setter
    def media_checkpoint(self, value: Callable[[], None] | None) -> None:
        self.browser.media_checkpoint = self.api.media_checkpoint = value

    def start_wake(self) -> None:
        self.browser.start_wake()

    def _browser_active(self, now: datetime) -> bool:
        until = self.data.get("browser_paused_until")
        return not until or aware(now) >= aware(datetime.fromisoformat(until))

    def _pause_browser(self, now: datetime) -> None:
        if self._browser_active(now):
            until = aware(now).astimezone(timezone.utc) + timedelta(hours=self.browser.pause_hours)
            self.data["browser_paused_until"] = until.isoformat()
            log.info("action=x_browser_failover_to_api until=%s", until.isoformat())

    def _resumed(self) -> None:
        self.data.pop("browser_paused_until", None)

    def _chat_browser_active(self, now: datetime) -> bool:
        return self._browser_active(now) and self.browser.chat_active(now)

    def _pause_browser_chat(self, now: datetime) -> None:
        self.browser.pause_chat(now, fallback=self.api.chat is not None)

    def _chat_failure(self, error: BrowserError, now: datetime) -> None:
        if error.kind == "chat_locked":
            self._pause_browser_chat(now)
        elif error.kind in _CHANNEL_ERRORS:
            self._pause_browser(now)
        else:
            raise error

    def _chat_resumed(self) -> None:
        self._resumed()
        self.browser.resume_chat()

    def _tools(self, browser: list[ToolSpec], api: list[ToolSpec]) -> list[ToolSpec]:
        active = self._chat_browser_active(self.clock())
        tools = {tool.name: tool for tool in browser if active or not tool.name.startswith("x_dm_")}
        for tool in api:
            if self.browser.allow_writes or not tool.writes:
                tools.setdefault(tool.name, tool)
        return list(tools.values())

    def public_tools(self) -> list[ToolSpec]:
        return self._tools(self.browser.public_tools(), self.api.public_tools())

    def conversation_tools(self) -> list[ToolSpec]:
        return self._tools(self.browser.conversation_tools(), self.api.conversation_tools())

    def _chat_order(self) -> tuple[XAdapter | XBrowserAdapter, ...]:
        return (self.browser, self.api) if self._chat_browser_active(self.clock()) else (self.api, self.browser)

    def private_listing(self) -> list[Json]:
        listing: dict[str, Json] = {}
        for adapter in self._chat_order():
            for item in adapter.private_listing():
                identity = canonical_conversation(item["conversation"])
                listing.setdefault(identity, {**item, "conversation": identity})
        return list(listing.values())

    def private_fingerprints(self) -> dict[str, str]:
        return {canonical_conversation(identity): fingerprint
                for identity, fingerprint in self.browser.private_fingerprints().items()}

    def unclaimed_events(self) -> tuple[InboundEvent, ...]:
        events: dict[str, InboundEvent] = {}
        for adapter in self._chat_order():
            for event in adapter.unclaimed_events():
                events.setdefault(event.event_id, event)
        return tuple(events.values())

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None:
        self.browser.acknowledge_events(events)
        self.api.acknowledge_events(events)

    def conversation_done(self, scope: Scope) -> None:
        self.browser.conversation_done(scope)
        self.api.conversation_done(scope)

    def validate(self, call: ToolCall) -> str | None:
        if (call.name.startswith("x_dm_") and isinstance(call.arguments, dict)
                and not self._chat_browser_active(self.clock())):
            return self.api.validate(call)
        return self.browser.validate(call)

    def attempt_details(self, call: ToolCall, scope: Scope) -> Json:
        return self.api.attempt_details(call, scope)

    def price(self, call: ToolCall) -> float:
        if call.name in _BROWSER_ONLY:
            return 0.0
        chat_image = call.name == "image_view" and isinstance(call.arguments, dict) and call.arguments.get("kind") == "x_chat"
        if call.name.startswith("x_dm_") or chat_image:
            if self._chat_browser_active(self.clock()) and (not chat_image or call.arguments.get("source") == "browser"):
                return 0.0
            return self.api.price(call)
        if not self._browser_active(self.clock()):
            return self.api.price(call)
        return 0.0

    def poll(self, state: Json) -> PollResult:
        self.data = state.get("data", self.data)
        streams = state.get("streams")
        if streams is None:
            streams = list(self.streams)
        if not isinstance(streams, list) or any(stream not in self.streams for stream in streams):
            raise ValueError("Invalid X poll streams")
        now = self.clock()
        progress = dict(state.get("progress", {}))
        if "mentions" not in streams:
            return self._poll_chat(state, now) if "dms" in streams else PollResult(cost_usd=0.0)
        # Finish an API page sequence with its original cursor before switching back.
        public_state = {**state, "streams": ["mentions"]}
        if self._browser_active(now) and not progress.get("mentions", {}).get("next_token"):
            try:
                public = self.browser.poll(public_state)
            except BrowserError as error:
                if error.kind not in _CHANNEL_ERRORS:
                    raise
                self._pause_browser(now)
                public = self.api.poll(public_state)
            else:
                self._resumed()
        else:
            public = self.api.poll(public_state)
        progress.pop("mentions", None)
        progress.update(public.progress)
        if "dms" not in streams:
            return PollResult(public.events, public.cursor, progress, public.reached_cursor, public.cost_usd)
        try:
            private = self._poll_chat({**state, "streams": ["dms"], "progress": progress}, now)
        except BrowserError as error:
            if error.kind != "quota_exceeded":
                raise
            return PollResult(public.events, public.cursor, progress, public.reached_cursor, public.cost_usd)
        cursor = json.loads(state["cursor"]) if state.get("cursor") else {"mentions": None, "dm": None}
        if public.cursor:
            cursor["mentions"] = json.loads(public.cursor).get("mentions")
        if private.cursor:
            cursor["dm"] = json.loads(private.cursor).get("dm", cursor.get("dm"))
        complete = public.reached_cursor and private.reached_cursor
        return PollResult(public.events + private.events, json.dumps(cursor) if complete else state.get("cursor"),
                          {**progress, **private.progress}, complete, (public.cost_usd or 0) + (private.cost_usd or 0))

    def _poll_chat(self, state: Json, now: datetime) -> PollResult:
        if self._chat_browser_active(now):
            try:
                result = self.browser.poll(state, propagate_lock=True)
            except BrowserError as error:
                self._chat_failure(error, now)
            else:
                self._chat_resumed()
                return result
        if self.api.chat is not None:
            return self.api.poll(state)
        return PollResult(cost_usd=0.0)

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        if call.name in _PUBLIC_WRITES or call.name == "x_dm_reply":
            if not self.browser.allow_writes:
                raise ValueError("X writes are disabled")
            if self.dry_run and call.name != "x_dm_reply":
                return ToolResult({"dry_run": True}, cost_usd=0.0)
        if call.name.startswith("x_dm_"):
            return self._execute_chat(call, scope, max_cost)
        if scope.kind != "main":
            raise PermissionError("X public tools require the main session")
        invalid = self.browser.validate(call)
        if invalid:
            raise ValueError(invalid)
        now = self.clock()
        if self._browser_active(now):
            try:
                result = self.browser.execute(call, scope, max_cost=max_cost)
            except BrowserError as error:
                if error.kind not in _CHANNEL_ERRORS:
                    raise
                self._pause_browser(now)
                if error.committed:
                    raise
            else:
                self._resumed()
                return result
        if call.name in _BROWSER_ONLY:
            until = self.data["browser_paused_until"]
            return ToolResult(f"X browser is paused until {until}; {call.name} is not available via fallback X API",
                              error=True, cost_usd=0.0)
        return self.api.execute(call, scope, max_cost=max_cost)

    def _execute_chat(self, call: ToolCall, scope: Scope, max_cost: float) -> ToolResult:
        now = self.clock()
        if not isinstance(call.arguments, dict):
            raise ValueError("Invalid X Chat arguments")
        if call.name == "x_dm_open":
            if scope.kind != "main":
                raise PermissionError("Private conversations must be opened from the main session")
        else:
            check_scope(scope, self.browser.account_id, call.arguments)
        if self.dry_run and call.name == "x_dm_reply":
            return ToolResult({"dry_run": True}, cost_usd=0.0)
        if self._chat_browser_active(now):
            try:
                result = self.browser.execute(call, scope, max_cost=max_cost)
            except BrowserError as error:
                self._chat_failure(error, now)
                if error.committed:
                    raise
            else:
                if not result.error:
                    self._chat_resumed()
                    return result
                # An unread API segment can outlive a cooldown and be absent from the browser list.
                if call.name != "x_dm_open" or self.api.chat is None:
                    return result
        if self.api.chat is None or self.api.chat.stale:
            return ToolResult("Browser X Chat is unavailable and no usable X Chat API keys are configured",
                              error=True, cost_usd=0.0)
        if call.name == "x_dm_open":
            if call.arguments.get("conversation") not in {item["conversation"] for item in self.api.private_listing()}:
                return ToolResult("Conversation is not in the fallback X Chat inbox", error=True, cost_usd=0.0)
        else:
            call = ToolCall(call.id, call.name, {**call.arguments, "conversation_id": scope.conversation_id,
                                                  "recipient_id": scope.user_id})
        # Carry request status across a switch before the first reply.
        state = self.data.get("browser_chat", {}).get("conversations", {}).get(scope.conversation_id, {})
        if call.name == "x_dm_reply" and state.get("is_request"):
            self.api.chat.data.setdefault("requests", {})[scope.conversation_id] = scope.user_id
        result = self.api.execute(call, scope, max_cost=max_cost)
        if call.name == "x_dm_reply" and state and not result.error:
            state["is_request"] = False
        return result

    def fetch_image(self, source: Json, *, original: bool = False) -> FetchedImage:
        now = self.clock()
        if source.get("kind") == "x_chat":
            if source.get("source") == "browser":
                if self._chat_browser_active(now):
                    try:
                        result = self.browser.fetch_image(source, original=original)
                    except BrowserError as error:
                        self._chat_failure(error, now)
                        if not source.get("media_hash_key") or self.api.chat is None:
                            raise
                    else:
                        self._chat_resumed()
                        return result
                if not source.get("media_hash_key") or self.api.chat is None:
                    raise XError(400, "This X Chat image needs the unlocked browser", cost_usd=0.0)
            return self.api.fetch_image(source, original=original)
        if source.get("kind") == "x_post" and source.get("url") and self._browser_active(now):
            try:
                result = self.browser.fetch_image(source, original=original)
            except BrowserError as error:
                if error.kind in {"rate_limited", "auth", "challenge"}:
                    self._pause_browser(now)
            else:
                self._resumed()
                return result
        return self.api.fetch_image(source, original=original)

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        name = attempt.get("record", {}).get("payload", {}).get("call", {}).get("name")
        if name == "x_dm_reply":
            api_attempt = attempt["record"]["payload"].get("chat") is not None
            if not api_attempt and self._chat_browser_active(now):
                try:
                    result = self.browser.reconcile(attempt, now, propagate=True)
                except BrowserError as error:
                    if error.kind in _CHANNEL_ERRORS or error.kind == "chat_locked":
                        self._chat_failure(error, now)
                else:
                    if result.status != "unknown":
                        self._chat_resumed()
                        return result
            if self.api.chat is not None:
                result = self.api.reconcile(attempt, now)
                # The SDK reports not_sent without a pending SDK message ID. That
                # absence says nothing about a click in a browser tab.
                if api_attempt or self.browser.chat is None or result.status != "not_sent":
                    return result
            return ReconcileResult("unknown", cost_usd=0.0)
        if name not in _PUBLIC_WRITES:
            return ReconcileResult("unknown", cost_usd=0.0)
        if self.browser.can_reconcile and self._browser_active(now):
            try:
                result = self.browser.reconcile(attempt, now)
            except BrowserError as error:
                if error.kind in _CHANNEL_ERRORS:
                    self._pause_browser(now)
            else:
                if result.status != "unknown":
                    self._resumed()
                    return result
        if name in _BROWSER_ONLY:
            return ReconcileResult("unknown", cost_usd=0.0)
        return self.api.reconcile(attempt, now)

    def classify_error(self, err: Exception) -> BackoffSignal:
        if isinstance(err, XError):
            return self.api.classify_error(err)
        if isinstance(err, BrowserError) and err.kind == "chat_locked":
            self._pause_browser_chat(self.clock())
            return BackoffSignal("none", says=self.browser.browser.clean(err.says),
                                 outcome="unknown" if err.committed else "not_sent")
        if isinstance(err, BrowserError) and err.kind in _CHANNEL_ERRORS:
            self._pause_browser(self.clock())
            return BackoffSignal("none", status=err.status, says=self.browser.browser.clean(err.says),
                                 outcome="unknown" if err.committed else "not_sent")
        return self.browser.classify_error(err)
