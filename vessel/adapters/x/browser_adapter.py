"""Read-only X timelines, search, mentions and public media over a browser session."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
import time
from typing import Callable
from urllib.parse import urlencode

from vessel.adapters.x import browser_selectors as selectors
from vessel.adapters.x.adapter import _latest, _schema, preview_url
from vessel.adapters.x.auth import utcnow
from vessel.adapters.x.browser_parse import extract_account_id, parse_tweets
from vessel.browser import CdpDriver
from vessel.browser.session import PacedBrowser
from vessel.browser.types import BrowserError, PageSnapshot
from vessel.core.prompt import quoted
from vessel.http import Transport, TransportError, UrllibTransport
from vessel.images.common import checked_image, dimensions
from vessel.interfaces import BrowserDriver
from vessel.types import (
    BackoffSignal, FetchedImage, InboundEvent, Json, PollResult, ReconcileResult, Scope, ToolCall,
    ToolResult, ToolSpec, aware,
)


class XBrowserAdapter:
    name = "x"
    label = "X"
    streams = ("mentions",)
    can_reconcile = False

    def __init__(self, settings: Json, *, driver: BrowserDriver | None = None,
                 transport: Transport | None = None, clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = time.sleep) -> None:
        self.account_id = settings["account_id"]
        self.clock = clock
        self.pause_hours = settings.get("pause_hours", 12.0)
        self.transport = transport if transport is not None else UrllibTransport()
        self.browser = PacedBrowser(
            driver if driver is not None else CdpDriver(settings["cdp_url"]),
            max_operations_per_wake=settings.get("max_operations_per_wake", 30),
            min_interval_seconds=settings.get("min_interval_seconds", 3.0),
            timeout_seconds=settings.get("timeout_seconds", 30.0), monotonic=monotonic, sleep=sleep,
        )
        self.data: Json = {}

    def start_wake(self) -> None:
        self.browser.reset_wake()

    def price(self, call: ToolCall) -> float:
        return 0.0

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        return ReconcileResult("not_sent", cost_usd=0.0)

    def conversation_tools(self) -> list[ToolSpec]:
        return []

    def public_tools(self) -> list[ToolSpec]:
        return [
            ToolSpec("x_read_timeline", "Read the reverse chronological home timeline via browser script (read-only mode).",
                     _schema({"count": {"type": "integer", "minimum": 5, "maximum": 20}}, ["count"]), price_usd=0.0),
            ToolSpec("x_search", "Search recent posts via browser script (read-only mode).",
                     _schema({"query": {"type": "string", "minLength": 1, "maxLength": 400},
                              "count": {"type": "integer", "minimum": 10, "maximum": 20}},
                             ["query", "count"]), price_usd=0.0),
        ]

    def _verify_account(self, snapshot: PageSnapshot) -> None:
        identity = extract_account_id(snapshot)
        if identity is not None and identity != self.account_id:
            raise BrowserError("auth", says="Browser is logged into a different X account than configured account_id")

    def _open(self, url: str, kind: str, *, secrets: tuple[str, ...] = ()) -> PageSnapshot:
        snapshot = self.browser.open_page(
            url, wait_patterns=selectors.WAIT_PATTERNS[kind], capture_patterns=selectors.CAPTURE_PATTERNS[kind],
            login_paths=selectors.LOGIN_PATHS, challenge_paths=selectors.CHALLENGE_PATHS,
            challenge_markers=selectors.CHALLENGE_MARKERS, count_quota=kind != "check", secrets=secrets,
        )
        if kind != "check":
            self._verify_account(snapshot)
        return snapshot

    def check(self) -> tuple[bool, str]:
        identity = extract_account_id(self._open(selectors.HOME_URL, "check"))
        if identity is None:
            return False, "X (browser): not logged in or account identity could not be read"
        if identity != self.account_id:
            return False, "X (browser): logged-in account does not match configured account_id"
        return True, "X (browser): account matches"

    def poll(self, state: Json) -> PollResult:
        if state.get("streams") is not None and "mentions" not in state["streams"]:
            return PollResult(cost_usd=0.0)
        cursor = json.loads(state["cursor"]) if state.get("cursor") else {"mentions": None}
        since_id = cursor.get("mentions")
        snapshot = self._open(selectors.MENTIONS_URL, "mentions")
        items = parse_tweets(snapshot, kind="mentions")
        events: list[InboundEvent] = []
        for item in items:
            if item["author_id"] == self.account_id or (since_id is not None and int(item["id"]) <= int(since_id)):
                continue
            ref_id = item["in_reply_to_status_id"] or next((post["id"] for post in item["context"]), None)
            raw = {key: item[key] for key in ("id", "author_id", "text", "context", "media")}
            events.append(InboundEvent("x", item["id"], "mention", item["conversation_id"], item["author_id"],
                                       item["text"], aware(datetime.fromisoformat(item["created_at"])), ref_id, raw))
        latest = _latest(since_id, items)
        return PollResult(tuple(events), json.dumps({**cursor, "mentions": latest}), {}, True, 0.0)

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        args = call.arguments
        if call.name not in ("x_read_timeline", "x_search") or not isinstance(args, dict):
            raise ValueError("Invalid X browser tool")
        if scope.kind != "main":
            raise PermissionError("X browser tools require the main session")
        search = call.name == "x_search"
        if set(args) != ({"query", "count"} if search else {"count"}):
            raise ValueError("Invalid X browser tool arguments")
        count = args["count"]
        if type(count) is not int or not (10 if search else 5) <= count <= 20:
            raise ValueError("Invalid X count")
        if search:
            if not isinstance(args["query"], str) or not 1 <= len(args["query"].strip()) <= 400:
                raise ValueError("Invalid X query")
            query = args["query"].strip()
            url = selectors.SEARCH_URL + "?" + urlencode({"q": query + " -filter:retweets", "f": "live"})
            snapshot = self._open(url, "search", secrets=(query,))
        else:
            snapshot = self._open(selectors.HOME_URL, "timeline")
        items = parse_tweets(snapshot, kind="search" if search else "timeline")
        posts = [{"id": item["id"], "author": f"x:{item['author_id']}", "created_at": item["created_at"],
                  "text": quoted(f"x:{item['author_id']}", item["created_at"], item["id"], item["text"]),
                  "media": item["media"]} for item in items[:count]]
        return ToolResult(posts, cost_usd=0.0, target_ids=tuple(post["id"] for post in posts))

    def fetch_image(self, source: Json, *, original: bool = False) -> FetchedImage:
        url = source.get("url")
        if source.get("kind") != "x_post" or not isinstance(url, str) or not url.startswith(selectors.MEDIA_PREFIX):
            raise BrowserError("unparsable", says="Image address must be on pbs.twimg.com")
        try:
            response = self.transport.request("GET", url if original else preview_url(url), {}, None,
                                              self.browser.timeout_seconds)
        except TransportError:
            raise BrowserError("unavailable", says="Image download failed") from None
        if response.status == 429:
            raise BrowserError("rate_limited", status=429, says="Rate limited by platform (HTTP 429)")
        if not 200 <= response.status < 300:
            raise BrowserError("unavailable", status=response.status, says="Image download failed")
        try:
            mime = checked_image(response.body)
            width, height = dimensions(response.body)
        except ValueError:
            raise BrowserError("unparsable", says="Invalid image from X") from None
        # Keep the original address for a subsequent sticker_save.
        return FetchedImage(response.body, mime, source.get("media_type", "photo"), url, 0.0, width, height)

    def classify_error(self, err: Exception) -> BackoffSignal:
        if not isinstance(err, BrowserError):
            return BackoffSignal("unknown", says=f"unexpected browser error ({type(err).__name__})", outcome="not_sent")
        says = self.browser.clean(err.says)
        if err.kind in {"auth", "challenge", "rate_limited"}:
            until = aware(self.clock()) + timedelta(hours=self.pause_hours)
            return BackoffSignal("global_pause", until=until, status=err.status, says=says, outcome="not_sent")
        if err.kind == "quota_exceeded":
            return BackoffSignal("none", says=says, outcome="not_sent")
        return BackoffSignal("unknown", status=err.status, says=says, outcome="not_sent")
