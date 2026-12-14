"""Browser-first public X actions with an OAuth fallback and API-only private chat."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import math
from typing import Callable

from vessel.adapters.x.adapter import XAdapter
from vessel.adapters.x.browser_adapter import XBrowserAdapter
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
        self.clock = browser.clock
        self.streams = ("mentions", "dms") if api.chat is not None else ("mentions",)
        self.data = {**api.data, **browser.data}
        self.dry_run = browser.dry_run
        self.owner_id = browser.owner_id
        self.media_source = browser.media_source or api.media_source
        self.media_checkpoint = browser.media_checkpoint or api.media_checkpoint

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

    def public_tools(self) -> list[ToolSpec]:
        tools = self.browser.public_tools()
        names = {tool.name for tool in tools}
        tools.extend(tool for tool in self.api.public_tools()
                     if tool.name not in names and (self.browser.allow_writes or not tool.writes))
        return tools

    def conversation_tools(self) -> list[ToolSpec]:
        return [tool for tool in self.api.conversation_tools() if self.browser.allow_writes or not tool.writes]

    def private_listing(self) -> list[Json]:
        return self.api.private_listing()

    def unclaimed_events(self) -> tuple[InboundEvent, ...]:
        return self.api.unclaimed_events()

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None:
        self.api.acknowledge_events(events)

    def conversation_done(self, scope: Scope) -> None:
        self.api.conversation_done(scope)

    def validate(self, call: ToolCall) -> str | None:
        return self.api.validate(call) if call.name.startswith("x_dm_") else self.browser.validate(call)

    def attempt_details(self, call: ToolCall, scope: Scope) -> Json:
        return self.api.attempt_details(call, scope)

    def price(self, call: ToolCall) -> float:
        if call.name in _BROWSER_ONLY:
            return 0.0
        chat_image = call.name == "image_view" and isinstance(call.arguments, dict) and call.arguments.get("kind") == "x_chat"
        if call.name.startswith("x_dm_") or chat_image or not self._browser_active(self.clock()):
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
        # Finish an API page sequence with its original cursor before switching back.
        if ("mentions" not in streams or not self._browser_active(now)
                or progress.get("mentions", {}).get("next_token")):
            return self.api.poll(state)
        try:
            public = self.browser.poll({**state, "streams": ["mentions"]})
        except BrowserError as error:
            if error.kind not in _CHANNEL_ERRORS:
                raise
            self._pause_browser(now)
            return self.api.poll(state)
        self._resumed()
        progress.pop("mentions", None)
        progress.update(public.progress)
        if "dms" not in streams:
            return PollResult(public.events, public.cursor, progress, public.reached_cursor, public.cost_usd)
        private = self.api.poll({**state, "streams": ["dms"], "progress": progress})
        cursor = json.loads(state["cursor"]) if state.get("cursor") else {"mentions": None, "dm": None}
        if public.cursor:
            cursor["mentions"] = json.loads(public.cursor).get("mentions")
        if private.cursor:
            cursor["dm"] = json.loads(private.cursor).get("dm", cursor.get("dm"))
        complete = public.reached_cursor and private.reached_cursor
        return PollResult(public.events + private.events, json.dumps(cursor) if complete else state.get("cursor"),
                          {**public.progress, **private.progress}, complete, (public.cost_usd or 0) + (private.cost_usd or 0))

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        if call.name in _PUBLIC_WRITES or call.name == "x_dm_reply":
            if not self.browser.allow_writes:
                raise ValueError("X writes are disabled")
            if self.dry_run:
                return ToolResult({"dry_run": True}, cost_usd=0.0)
        if call.name.startswith("x_dm_"):
            return self.api.execute(call, scope, max_cost=max_cost)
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

    def fetch_image(self, source: Json, *, original: bool = False) -> FetchedImage:
        now = self.clock()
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
            return self.api.reconcile(attempt, now)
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
        if isinstance(err, BrowserError) and err.kind in _CHANNEL_ERRORS:
            self._pause_browser(self.clock())
            return BackoffSignal("none", status=err.status, says=self.browser.browser.clean(err.says),
                                 outcome="unknown" if err.committed else "not_sent")
        return self.browser.classify_error(err)
