"""Public X operations through a logged-in browser session."""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
import re
import time
from typing import Callable
from urllib.parse import urlencode, urlsplit

from vessel.adapters.x import browser_selectors as selectors
from vessel.adapters.x.adapter import _latest, _normalized_text, _read_result, _schema, _stamp, preview_url
from vessel.adapters.x.auth import utcnow
from vessel.adapters.x.browser_parse import (
    cookie_account_id, extract_account_id, parse_create_friendship, parse_create_retweet, parse_create_tweet,
    parse_favorite_tweet, parse_following, parse_liked, parse_reposted, parse_tweets,
)
from vessel.browser import CdpDriver
from vessel.browser.session import PacedBrowser
from vessel.browser.types import BrowserError, BrowserFile, BrowserStep, PageSnapshot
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

    def __init__(self, settings: Json, *, driver: BrowserDriver | None = None,
                 transport: Transport | None = None, clock: Callable[[], datetime] = utcnow,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], object] = time.sleep,
                 media_source: Callable[[str], tuple[bytes, str]] | None = None,
                 media_checkpoint: Callable[[], None] | None = None) -> None:
        self.account_id = settings["account_id"]
        self.clock = clock
        self.pause_hours = settings.get("pause_hours", 2.0)
        self.target_stop_hours = settings.get("target_stop_hours", 24.0)
        self.allow_writes: bool = settings.get("allow_writes", True)
        self.can_reconcile = self.allow_writes
        self.media_source = media_source
        self.media_checkpoint = media_checkpoint
        self.dry_run = False
        self.owner_id: str | None = None
        self.transport = transport if transport is not None else UrllibTransport()
        self.browser = PacedBrowser(
            driver if driver is not None else CdpDriver(settings["cdp_url"]),
            max_operations_per_wake=settings.get("max_operations_per_wake"),
            min_interval_seconds=settings.get("min_interval_seconds", 3.0),
            timeout_seconds=settings.get("timeout_seconds", 30.0), monotonic=monotonic, sleep=sleep,
        )
        self.data: Json = {}

    def start_wake(self) -> None:
        self.browser.reset_wake()

    def price(self, call: ToolCall) -> float:
        return 0.0

    def validate(self, call: ToolCall) -> str | None:
        if not isinstance(call.arguments, dict):
            return "Invalid X browser arguments"
        if call.name == "x_follow" and call.arguments.get("user_id") == self.account_id:
            return "Cannot follow your own account"
        if call.name in {"x_post", "x_reply"}:
            images = call.arguments.get("images", [])
            if not isinstance(images, list) or len(images) > 4:
                return "Expected at most four drawing IDs"
        return None

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        if not self.can_reconcile:
            return ReconcileResult("not_sent", cost_usd=0.0)
        unknown = ReconcileResult("unknown", cost_usd=0.0)
        try:
            record = attempt["record"]
            call = record["payload"]["call"]
            name, args = call["name"], call["arguments"]
            target = args.get("user_id" if name == "x_follow" else "target_id")
            if name != "x_post" and (not isinstance(target, str) or not re.fullmatch(r"[0-9]+", target)):
                return unknown
            if name in {"x_like", "x_repost", "x_follow"}:
                if name in {"x_like", "x_repost"}:
                    page = self._open(selectors.STATUS_URL.format(post_id=target), "tweet_detail")
                    active = parse_liked(page, target) if name == "x_like" else parse_reposted(page, target)
                else:
                    page = self._open(selectors.USER_URL.format(user_id=target), "user_by_rest_id")
                    active = parse_following(page, target)
                if active is None:
                    return unknown
                return ReconcileResult("sent" if active else "not_sent", cost_usd=0.0)
            if name not in {"x_post", "x_reply"}:
                return unknown
            attempted = _stamp(record["ts"])

            def match(snapshot: PageSnapshot) -> str | None:
                for post in parse_tweets(snapshot, kind="user_tweets"):
                    created = _stamp(post["created_at"])
                    if post["author_id"] != self.account_id or created < attempted - timedelta(minutes=1):
                        continue
                    if post["retweeted_target_id"] or post["in_reply_to_status_id"] != target:
                        continue
                    text = args.get("text", "")
                    if not text.strip() and args.get("images"):
                        found = bool(post["media"]) and created >= attempted
                    else:
                        found = name == "x_reply" or _normalized_text(post["text"]) == _normalized_text(text)
                    if found:
                        return post["id"]
                return None

            page = self._open(selectors.USER_URL.format(user_id=self.account_id), "user_tweets")
            found_id = match(page)
            if found_id is None and name == "x_reply":
                path = urlsplit(page.url).path.rstrip("/")
                if re.fullmatch(r"/[A-Za-z0-9_]+", path) and path.lower() != "/home":
                    found_id = match(self._open(f"https://x.com{path}/with_replies", "user_tweets"))
            if found_id is not None:
                return ReconcileResult("sent", found_id, 0.0)
            return ReconcileResult("not_sent", cost_usd=0.0)
        except BrowserError as error:
            if error.kind in {"auth", "challenge", "rate_limited"}:
                raise
            return unknown
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return unknown

    def conversation_tools(self) -> list[ToolSpec]:
        return []

    def public_tools(self) -> list[ToolSpec]:
        tools = [
            ToolSpec("x_read_timeline", "Read the reverse chronological home timeline.",
                     _schema({"count": {"type": "integer", "minimum": 5, "maximum": 20}}, ["count"]), price_usd=0.0),
            ToolSpec("x_search", "Search recent posts.",
                     _schema({"query": {"type": "string", "minLength": 1, "maxLength": 400},
                              "count": {"type": "integer", "minimum": 10, "maximum": 20}},
                             ["query", "count"]), price_usd=0.0),
        ]
        if self.allow_writes:
            string = {"type": "string"}
            content = {"text": string, "images": {"type": "array", "items": string, "maxItems": 4}}
            target = {"target_id": string}
            media = " Supply text or up to four drawing IDs or names, or both."
            tools.extend([
                ToolSpec("x_post", "Publish a post." + media, _schema(content, []), True, price_usd=0.0),
                ToolSpec("x_reply", "Reply to a known post." + media,
                         _schema({**target, **content}, ["target_id"]), True, "target_id", 0.0),
                ToolSpec("x_repost", "Repost a known post.", _schema(target, ["target_id"]), True, "target_id", 0.0),
                ToolSpec("x_like", "Like a known post.", _schema(target, ["target_id"]), True, "target_id", 0.0),
                ToolSpec("x_follow", "Follow an author seen this round.",
                         _schema({"user_id": string}, ["user_id"]), True, "user_id", 0.0),
            ])
        return tools

    def _preflight_account(self, snapshot: PageSnapshot) -> None:
        if cookie_account_id(snapshot) != self.account_id or extract_account_id(snapshot) != self.account_id:
            raise BrowserError("auth", "Cannot confirm the configured X account before writing")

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
        spec = next((tool for tool in self.public_tools() if tool.name == call.name), None)
        if spec is None or not isinstance(args, dict):
            raise ValueError("Invalid X browser tool")
        if scope.kind != "main":
            raise PermissionError("X browser tools require the main session")
        if spec.writes:
            if set(args) - spec.parameters["properties"].keys() or not set(spec.parameters["required"]) <= args.keys():
                raise ValueError("Invalid X browser tool arguments")
            target = args.get(spec.target_arg) if spec.target_arg else None
            if spec.target_arg and (not isinstance(target, str) or not re.fullmatch(r"[0-9]+", target)):
                raise ValueError("Invalid X target ID")
            if call.name == "x_follow" and target == self.account_id:
                raise ValueError("Cannot follow your own account")
            if self.dry_run:
                return ToolResult({"dry_run": True}, cost_usd=0.0)
            try:
                return self._write(call.name, args, target)
            except BrowserError as error:
                error.target = target
                error.says = self.browser.clean(error.says)
                error.args = (error.says,)
                raise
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
        return _read_result(posts, items[:count], 0.0)

    def _load_images(self, identities: list[str]) -> tuple[BrowserFile, ...]:
        if (not isinstance(identities, list) or len(identities) > 4
                or not all(isinstance(identity, str) and identity.strip() for identity in identities)):
            raise ValueError("Expected at most four drawing IDs")
        files = []
        for identity in identities:
            if self.media_source is None:
                raise ValueError("Drawing media source is unavailable")
            try:
                data, mime = self.media_source(identity)
                extension = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[mime]
            except Exception:
                raise ValueError("Drawing bytes are unavailable or unsupported") from None
            files.append(BrowserFile(f"{identity}.{extension}", mime, data))
        return tuple(files)

    def _write(self, name: str, args: Json, target: str | None) -> ToolResult:
        steps: list[BrowserStep] = []
        url = selectors.STATUS_URL.format(post_id=target)
        text = args.get("text", "")
        if name in {"x_post", "x_reply"}:
            if not isinstance(text, str) or not (text.strip() or args.get("images")):
                raise ValueError("Text is required without images")
            files = self._load_images(args.get("images", []))
            kind = "create_tweet"
            if name == "x_post":
                url = selectors.COMPOSE_URL
            steps.append(BrowserStep("wait_selector", selectors.TEXTAREA))
            steps.append(BrowserStep("insert_text" if text else "click", selectors.TEXTAREA, text=text))
            if files:
                steps.extend([BrowserStep("attach_files", selectors.FILE_INPUT, files=files),
                              BrowserStep("wait_selector", selectors.ATTACHMENT_PREVIEW)])
            button = selectors.POST_BUTTON if name == "x_post" else selectors.REPLY_BUTTON
        elif name == "x_repost":
            kind, button = "create_retweet", selectors.RETWEET_CONFIRM
            steps.append(BrowserStep("click", selectors.post_button(selectors.RETWEET_BUTTON, args["target_id"])))
        elif name == "x_like":
            kind, button = "favorite_tweet", selectors.post_button(selectors.LIKE_BUTTON, args["target_id"])
        else:
            url = selectors.USER_URL.format(user_id=target)
            kind, button = "create_friendship", selectors.follow_button(args["user_id"])
        steps.append(BrowserStep("click", button, commit=True))

        def preflight(page: PageSnapshot) -> None:
            self._preflight_account(page)
            if target is not None:
                check = {"x_like": parse_liked, "x_follow": parse_following, "x_repost": parse_reposted}.get(name)
                if check is not None and check(page, target):
                    raise BrowserError("already_done")

        try:
            page = self.browser.run_steps(
                url, tuple(steps), wait_patterns=selectors.WAIT_PATTERNS[kind],
                capture_patterns=selectors.CAPTURE_PATTERNS[kind], login_paths=selectors.LOGIN_PATHS,
                challenge_paths=selectors.CHALLENGE_PATHS, challenge_markers=selectors.CHALLENGE_MARKERS,
                preflight=preflight, secrets=(text,) if text else (),
            )
        except BrowserError as error:
            if error.kind != "already_done":
                raise
            already = {"x_like": {"liked": True, "already_liked": True},
                       "x_repost": {"reposted": True, "already_reposted": True},
                       "x_follow": {"followed": True, "already_following": True}}
            return ToolResult(already[name], cost_usd=0.0)
        if name in {"x_post", "x_reply"}:
            identity = parse_create_tweet(page)
            return ToolResult({"id": identity}, cost_usd=0.0, target_ids=(identity,))
        if name == "x_repost":
            return ToolResult({"reposted": parse_create_retweet(page)}, cost_usd=0.0)
        if name == "x_like":
            return ToolResult({"liked": parse_favorite_tweet(page)}, cost_usd=0.0)
        return ToolResult({"followed": parse_create_friendship(page)}, cost_usd=0.0)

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
        outcome = "unknown" if getattr(err, "committed", False) else "not_sent"
        if not isinstance(err, BrowserError):
            return BackoffSignal("unknown", says=f"unexpected browser error ({type(err).__name__})", outcome=outcome)
        says = self.browser.clean(err.says)
        if err.kind == "rejected":
            text = says.casefold()
            if err.target and (err.code in {34, 144} or any(word in text for word in (
                    "deleted", "not found", "does not exist"))):
                return BackoffSignal("permanent", err.target, status=err.status, says=says, outcome="not_sent")
            if err.target and (err.code in {136, 179, 385} or any(word in text for word in (
                    "blocked", "protected", "not visible", "invisible", "cannot", "not authorized", "not allowed"))):
                until = aware(self.clock()) + timedelta(hours=self.target_stop_hours)
                return BackoffSignal("target_stop", err.target, until, err.status, says, "not_sent")
            return BackoffSignal("none", status=err.status, says=says, outcome="not_sent")
        if err.kind in {"auth", "challenge", "rate_limited"}:
            until = aware(self.clock()) + timedelta(hours=self.pause_hours)
            return BackoffSignal("global_pause", until=until, status=err.status, says=says, outcome=outcome)
        if err.kind == "quota_exceeded":
            return BackoffSignal("none", says=says, outcome="not_sent")
        return BackoffSignal("unknown", status=err.status, says=says, outcome=outcome)
