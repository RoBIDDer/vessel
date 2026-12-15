"""X polling, scoped tools, conservative prices and outbound reconciliation."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import base64
from html import unescape
import json
import logging
import math
from pathlib import Path
import re
from typing import Callable, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from vessel.adapters.x.auth import XAuth, utcnow
from vessel.adapters.x.client import XClient, XError
from vessel.adapters.x.chat import KEY_RETRY_EVENTS, XChat, api_conversation, dimensions, pending_key
from vessel.adapters.x.chat_crypto import XdkChatCrypto
from vessel.interfaces import ChatCrypto
from vessel.adapters.x.prices import prices
from vessel.adapters.x.time import query_time
from vessel.core.prompt import quoted
from vessel.http import Transport, TransportError
from vessel.images.common import MAX_IMAGE_BYTES, checked_image as common_checked_image
from vessel.types import BackoffSignal, FetchedImage, InboundEvent, Json, PollResult, ReconcileResult, Scope, ToolCall, ToolResult, ToolSpec, aware

log = logging.getLogger(__name__)
TWEET_FIELDS = "id,text,author_id,created_at,conversation_id,referenced_tweets,attachments"
LINK = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.[a-z]{2,}(/|\b)", re.IGNORECASE)


def post_media(item: Json) -> list[Json]:
    return [{"kind": "x_post", "post_id": item["id"], "media_key": key}
            for key in item.get("attachments", {}).get("media_keys", [])]


def preview_url(url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    extension = re.search(r"\.(jpg|png|webp)$", parts.path, re.IGNORECASE)
    file_format = extension[1].lower() if extension else query.get("format", "jpg")
    query.update(format=file_format, name="small")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def checked_image(data: bytes) -> str:
    try:
        return common_checked_image(data)
    except ValueError as error:
        raise XError(400, str(error), cost_usd=0) from None


def _schema(properties: Json, required: list[str]) -> Json:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _latest(previous: str | None, items: list[Json]) -> str | None:
    ids = [str(item["id"]) for item in items]
    if previous is not None:
        ids.append(previous)
    return max(ids, key=int) if ids else None


def _read_result(posts: list[Json], items: list[Json], cost: float) -> ToolResult:
    targets = dict.fromkeys(identity for item in items
                            for identity in (item["id"], item.get("author_id")) if identity)
    authors = dict.fromkeys(item["author_id"] for item in items if item.get("author_id"))
    return ToolResult(posts, cost_usd=cost, target_ids=tuple(targets), author_ids=tuple(authors))


def _items(result: Json) -> list[Json]:
    data = result.get("data", [])
    if not isinstance(data, list) or any(not isinstance(item, dict) or not isinstance(item.get("id"), str) or
                                       not re.fullmatch(r"[0-9]+", item["id"]) for item in data):
        raise XError(200, "unparsable response from X", unparsable=True)
    return data


def _stamp(value: str) -> datetime:
    return aware(datetime.fromisoformat(value))


@contextmanager
def _read_cost(spent: float, worst: float) -> Iterator[None]:
    """Bill completed pages plus an uncertain page, never an HTTP rejection."""
    try:
        yield
    except XError as error:
        uncertain = error.status is None or 200 <= error.status < 300
        error.cost_usd = spent + (worst if uncertain else 0.0)
        raise
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        raise XError(200, "unparsable response from X", unparsable=True, cost_usd=spent + worst) from None


def _normalized_text(text: str) -> str:
    text = unescape(text)
    text = re.sub(r"^(?:\s*@[a-zA-Z0-9_]+\b)+\s*", "", text)
    text = re.sub(r"https?://\S+", "", text, flags=re.IGNORECASE)
    return " ".join(text.split())


class XAdapter:
    name = "x"
    label = "X"
    private_hint = "X does not provide message counts, so you can read a few first."
    streams = ("mentions", "dms")

    def __init__(self, settings: Json, data_dir: Path, client_id: str, client_secret: str,
                 transport: Transport | None = None, *, clock: Callable[[], datetime] = utcnow,
                 media_source: Callable[[str], tuple[bytes, str]] | None = None,
                 media_checkpoint: Callable[[], None] | None = None,
                 chat_crypto: ChatCrypto | None = None) -> None:
        self.settings = settings
        self.watch_minutes = settings.get("watch_minutes", 10)
        self.account_id = settings["account_id"]
        self.prices = prices(settings)
        self.poll_settings = {"mention_page_size": 20, **settings.get("poll", {})}
        self.clock = clock
        self.auth = XAuth(settings, data_dir, client_id, client_secret, transport, clock=clock)
        self.client = XClient(self.auth)
        self.data: Json = {}
        self.dry_run = False
        self.owner_id: str | None = None
        self.media_source = media_source
        self.media_checkpoint = media_checkpoint
        self.chat = XChat(self, chat_crypto if chat_crypto is not None else XdkChatCrypto()) if settings.get("chat_keys_env") else None
        if self.chat is None:
            log.info("action=x_chat_disabled reason=no_keys")

    def validate(self, call: ToolCall) -> str | None:
        text = call.arguments.get("text", "")
        if call.name == "x_dm_reply" and isinstance(text, str) and len(text.encode("utf-8")) > 11000:
            return "X Chat text is too long (maximum 11000 UTF-8 bytes)"
        return None

    def attempt_details(self, call: ToolCall, scope: Scope) -> Json:
        if call.name == "x_dm_reply":
            identity = pending_key(scope.conversation_id, call.arguments.get("text", ""), call.arguments.get("images", []))
            pending = self.data.get("chat", {}).get("pending", {}).get(identity)
            return {"record": {"payload": {"chat": deepcopy(pending)}}} if pending is not None else {}
        if call.name in {"x_post", "x_reply"} and call.arguments.get("images"):
            return {"media": {identity: deepcopy(self.data.get("media", {}).get(identity + ":tweet_image"))
                              for identity in call.arguments["images"]}}
        return {}

    def public_tools(self) -> list[ToolSpec]:
        text = {"type": "string"}
        target = {"type": "string"}
        images = {"type": "array", "items": {"type": "string"}}
        weighted = "X counts weighted characters: CJK characters count as 2, maximum 280."
        read = "Returned post IDs may be reposted in this round."
        media = " Optional images are drawing IDs or names; text may be empty with images. Vessel imposes no image count limit."
        tools = [
            ToolSpec("x_post", "Publish a post. " + weighted + media, _schema({"text": text, "images": images}, []), True),
            ToolSpec("x_reply", "Reply only to a post mentioning you; otherwise X rejects it. " + weighted + media,
                     _schema({"target_id": target, "text": text, "images": images}, ["target_id"]), True, "target_id"),
            ToolSpec("x_repost", "Repost a known post.", _schema({"target_id": target}, ["target_id"]), True, "target_id"),
            ToolSpec("x_read_timeline", "Read the reverse chronological timeline. " + read,
                     _schema({"count": {"type": "integer", "minimum": 5, "maximum": 20}}, ["count"])),
            ToolSpec("x_search", "Search recent posts. " + read,
                     _schema({"query": {"type": "string", "maxLength": 400}, "count": {"type": "integer", "minimum": 10, "maximum": 20}},
                             ["query", "count"])),
        ]
        if self.chat is not None and not self.chat.stale:
            tools.append(ToolSpec("x_dm_open", "Open a private conversation from this round's list. "
                "X does not provide message counts; you can read a few first. Bodies stay out of the main session. "
                "This person's private session will run after the main session ends.",
                _schema({"conversation": {"type": "string"}, "count": {"type": "integer", "minimum": 1}}, ["conversation", "count"])))
        return tools

    def conversation_tools(self) -> list[ToolSpec]:
        if self.chat is None or self.chat.stale:
            return []
        return [ToolSpec("x_dm_reply", "Reply to this private conversation; code fixes the recipient. "
                         "Images are drawing IDs or names; text may be empty with images. Vessel imposes no image count limit.",
                         _schema({"text": {"type": "string"}, "images": {"type": "array", "items": {"type": "string"}}}, []),
                         True),
                ToolSpec("x_dm_read_more", "Read earlier unread messages in this private conversation; code fixes the conversation.",
                         _schema({"count": {"type": "integer", "minimum": 1}}, ["count"]))]

    def private_listing(self) -> list[Json]:
        return self.chat.listing() if self.chat is not None and not self.chat.stale else []

    def unclaimed_events(self) -> tuple[InboundEvent, ...]:
        return tuple(InboundEvent(**{**item, "created_at": _stamp(item["created_at"])})
                     for item in self.chat.data.get("received", [])) if self.chat is not None else ()

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None:
        if self.chat is not None:
            identities = {event.event_id for event in events}
            self.chat.data["received"] = [item for item in self.chat.data.get("received", []) if item["event_id"] not in identities]
            self.chat.checkpoint()

    def price(self, call: ToolCall) -> float:
        p = self.prices
        args = call.arguments if isinstance(call.arguments, dict) else {}
        if call.name == "image_view":
            return p["image_lookup_post"] if args.get("kind") == "x_post" else p["chat_media_download"]
        if call.name == "x_poll":
            streams = args.get("streams")
            streams = self.streams if streams is None else streams
            return math.inf if "mentions" in streams else 0.0
        if call.name in {"x_dm_open", "x_dm_read_more"}:
            return math.inf
        if call.name in {"x_post", "x_reply"}:
            base = p["post_create_link"] if LINK.search(str(args.get("text", ""))) else p["post_create"]
            return base + len(args.get("images", [])) * p["media_upload"]
        if call.name == "x_repost":
            return p["repost"] + len(args.get("images", [])) * p["media_upload"]
        if call.name == "x_dm_reply":
            # A cold SDK cache first tries one event, then a fixed recovery page.
            return p["chat_send"] + len(args.get("images", [])) * p["media_upload"] + (1 + KEY_RETRY_EVENTS) * p["chat_event_read"]
        if call.name in {"x_read_timeline", "x_search"}:
            count = args.get("count")
            low = 10 if call.name == "x_search" else 5
            if isinstance(count, bool) or not isinstance(count, int) or not low <= count <= 20:
                count = 20
            return count * p["post_read"]
        if call.name == "x_reconcile":
            return max(10 * p["post_read"], 10 * p["chat_event_read"])
        raise ValueError("Unknown X tool")

    @staticmethod
    def _partial_error(result: Json, items: list[Json]) -> bool:
        refs = {str(ref["id"]) for item in items for ref in item.get("referenced_tweets", [])}
        for error in result.get("errors", []):
            if not isinstance(error, dict):
                return True
            if error.get("parameter") == "referenced_tweets.id":
                continue
            identity = error.get("resource_id", error.get("value", error.get("id")))
            if error.get("resource_type") == "tweet" and str(identity) in refs:
                continue
            return True
        return False

    def _mention(self, item: Json, includes: list[Json]) -> InboundEvent:
        contexts = []
        refs = item.get("referenced_tweets", [])
        for ref in refs:
            if ref.get("type") not in {"replied_to", "quoted"}:
                continue
            original = next((post for post in includes if post["id"] == ref["id"]), None)
            if original is not None:
                contexts.append({"relation": ref["type"], "id": original["id"],
                                 "author_id": original.get("author_id", ""), "text": unescape(original.get("text", "")),
                                 "media": post_media(original)})
        ref_id = next((ref["id"] for relation in ("replied_to", "quoted") for ref in refs if ref.get("type") == relation), None)
        return InboundEvent("x", item["id"], "mention", item.get("conversation_id") or item["id"],
                            item["author_id"], unescape(item["text"]), _stamp(item["created_at"]), ref_id,
                            {**item, "context": contexts, "media": post_media(item)})

    def _download_image(self, url: str, *, original: bool) -> bytes:
        if not isinstance(url, str) or not url.startswith("https://pbs.twimg.com/"):
            raise XError(400, "Image address must be on pbs.twimg.com", cost_usd=0)
        if not original:
            url = preview_url(url)
        try:
            response = self.auth.transport.request("GET", url, {}, None, self.settings.get("timeout_seconds", 30))
        except TransportError:
            raise XError(None, "Image download failed", cost_usd=0) from None
        if not 200 <= response.status < 300:
            raise XError(None, f"Image download failed (HTTP {response.status})", cost_usd=0)
        return response.body

    def fetch_image(self, source: Json, *, original: bool) -> FetchedImage:
        spent = 0.0
        try:
            if source["kind"] == "x_post":
                kind, url = "photo", source.get("url") if original else None
                width, height = 0, 0
                if url is None:
                    price = self.prices["image_lookup_post"]
                    with _read_cost(0, price):
                        result = self.client.request("GET", f"/2/tweets/{source['post_id']}", params={
                            "expansions": "attachments.media_keys",
                            "media.fields": "media_key,type,url,preview_image_url,width,height"})
                        # Even a missing attachment is a completed lookup.
                        spent = price
                        media = next((item for item in result.get("includes", {}).get("media", [])
                                      if item.get("media_key") == source["media_key"]), None)
                        if media is None or media.get("type") not in {"photo", "animated_gif", "video"}:
                            raise XError(200, "Image attachment is unavailable", unparsable=True)
                        kind = media["type"]
                        url = media.get("url" if kind == "photo" else "preview_image_url")
                        if not url:
                            raise XError(200, "Image address is unavailable", unparsable=True)
                        width, height = media.get("width", 0), media.get("height", 0)
                data = self._download_image(url, original=original)
            elif source["kind"] == "x_chat":
                if self.chat is None:
                    raise XError(400, "This image cannot be opened right now", cost_usd=0)
                price = self.prices["chat_media_download"]
                with _read_cost(0, price):
                    encrypted = self.client.request_bytes("GET", f"/2/chat/media/{api_conversation(source['conversation_id'])}/{source['media_hash_key']}")
                spent = price
                checked_size = len(encrypted)
                if checked_size > MAX_IMAGE_BYTES:
                    raise XError(400, "Image exceeds 5 MB", cost_usd=spent)
                data = self.chat.decrypt_media(source, encrypted)
                kind, url = "photo", None
                width, height = source.get("width", 0), source.get("height", 0)
            else:
                raise XError(400, "Unsupported image source", cost_usd=0)
            mime = checked_image(data)
            actual_width, actual_height = dimensions(data)
            return FetchedImage(data, mime, kind, url, spent, actual_width or width, actual_height or height)
        except XError as error:
            error.cost_usd = max(spent, error.cost_usd or 0)
            raise

    def poll(self, state: Json) -> PollResult:
        self.data = state.get("data", self.data)
        cursor = json.loads(state["cursor"]) if state.get("cursor") else {"mentions": None, "dm": None}
        progress = deepcopy(state.get("progress", {}))
        requested = state.get("streams")
        explicit_streams = requested is not None
        if requested is None:
            requested = list(self.streams)
        if not isinstance(requested, list) or any(stream not in self.streams for stream in requested):
            raise ValueError("Invalid X poll streams")
        selected = [stream for stream in requested if stream != "dms"]
        for stream in selected:
            progress.setdefault(stream, {"latest": cursor.get(stream), "next_token": None, "done": False})
            if explicit_streams and progress[stream].get("done"):
                # An explicit check starts a fresh sweep after the saved checkpoint.
                latest = progress[stream].get("latest", cursor.get(stream))
                progress[stream] = {"latest": latest, "since_id": latest, "next_token": None, "done": False}
        max_cost = state.get("max_cost", self.price(ToolCall("poll", "x_poll", {"streams": requested})))
        spent = 0.0
        events: list[InboundEvent] = []

        def affordable(worst: float) -> bool:
            return spent + worst <= float(max_cost) + 1e-12

        mention = progress.get("mentions", {})
        mention_cursor = mention.get("since_id", cursor.get("mentions"))
        while "mentions" in selected:
            # A mention can reference both a replied-to post and a quoted post.
            worst = self.poll_settings["mention_page_size"] * (self.prices["mention_read"] + 2 * self.prices["post_read"])
            if mention.get("done") or not affordable(worst):
                break
            params: Json = {"max_results": self.poll_settings["mention_page_size"], "tweet.fields": TWEET_FIELDS,
                            "expansions": "referenced_tweets.id"}
            if mention_cursor:
                params["since_id"] = mention_cursor
            if mention.get("next_token"):
                params["pagination_token"] = mention["next_token"]
            with _read_cost(spent, worst):
                result = self.client.request("GET", f"/2/users/{self.account_id}/mentions", params=params)
                items = _items(result)
                includes = _items({"data": result.get("includes", {}).get("tweets", [])})
                spent += len(items) * self.prices["mention_read"] + len(includes) * self.prices["post_read"]
                events.extend(self._mention(item, includes) for item in items if item["author_id"] != self.account_id)
                if self._partial_error(result, items):
                    progress["mentions"] = {**mention, "latest": mention_cursor, "next_token": None, "done": False}
                    break
                mention["latest"] = _latest(mention.get("latest"), items)
                next_token = result.get("meta", {}).get("next_token")
                if next_token and next_token == mention.get("next_token"):
                    raise XError(200, "invalid X mention pagination", unparsable=True)
                mention["next_token"] = next_token
                mention["done"] = not bool(mention["next_token"])

        chat_complete = True
        if "dms" in requested and self.chat is not None:
            try:
                private, cost, chat_complete = self.chat.poll(max(0.0, float(max_cost) - spent))
            except XError as error:
                error.cost_usd = spent + (error.cost_usd or 0)
                raise
            events.extend(private)
            spent += cost
        complete = chat_complete and all(progress[stream].get("done") for stream in selected)
        merged = dict(cursor)
        if complete:
            merged.update({stream: progress[stream].get("latest") for stream in selected})
            for stream in selected:
                progress.pop(stream, None)
        new_cursor = json.dumps(merged) if complete else state.get("cursor")
        return PollResult(tuple(events), new_cursor, progress, complete, spent)

    def _upload_media(self, images: list[str], category: str) -> tuple[list[str], float]:
        if self.media_source is None:
            raise XError(400, "drawing media source is unavailable", cost_usd=0)
        ids: list[str] = []
        spent = 0.0
        cache = self.data.setdefault("media", {})
        now = aware(self.clock())
        removed = False
        for key, saved in list(cache.items()):
            try:
                if isinstance(saved, dict) and timedelta(0) <= now - _stamp(saved["at"]) < timedelta(hours=24):
                    continue
            except (ValueError, TypeError, KeyError):
                pass
            del cache[key]
            removed = True
        if removed and self.media_checkpoint is not None:
            self.media_checkpoint()
        for identity in images:
            key = identity + ":" + category
            saved = cache.get(key)
            if isinstance(saved, dict):
                try:
                    age = now - _stamp(saved["at"])
                    if timedelta(0) <= age < timedelta(hours=24) and isinstance(saved.get("id"), str) and saved["id"]:
                        ids.append(saved["id"])
                        continue
                except (ValueError, TypeError, KeyError):
                    pass
            try:
                data, _ = self.media_source(identity)
            except Exception:
                raise XError(400, "drawing bytes are unavailable", cost_usd=spent) from None
            try:
                result = self.client.request("POST", "/2/media/upload", body={
                    "media": base64.b64encode(data).decode("ascii"), "media_category": category})
                uploaded = result.get("data")
                media_id = uploaded.get("id") if isinstance(uploaded, dict) else None
                if not isinstance(media_id, str) or not media_id:
                    raise XError(200, "unparsable media upload response from X", path="/2/media/upload", unparsable=True)
            except XError as error:
                error.cost_usd = spent
                raise
            spent += self.prices["media_upload"]
            cache[key] = {"id": media_id, "at": now.isoformat()}
            ids.append(media_id)
            if self.media_checkpoint is not None:
                self.media_checkpoint()
        return ids, spent

    def execute(self, call: ToolCall, scope: Scope, *, max_cost: float = math.inf) -> ToolResult:
        specs = {spec.name: spec for spec in self.public_tools() + self.conversation_tools()}
        if call.name not in specs or not isinstance(call.arguments, dict):
            raise ValueError("Invalid X tool")
        spec = specs[call.name]
        args = call.arguments
        allowed = set(spec.parameters["properties"])
        if call.name in {"x_dm_reply", "x_dm_read_more"}:
            allowed |= {"recipient_id", "conversation_id"}
        if set(args) - allowed or any(key not in args for key in spec.parameters["required"]):
            raise ValueError("Invalid X tool arguments")
        for key in ("text", "target_id", "query"):
            if key in args and not isinstance(args[key], str):
                raise ValueError("Expected a string")
        if call.name in {"x_dm_open", "x_dm_read_more"}:
            count = args["count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise ValueError("Invalid X count")
            if call.name == "x_dm_open":
                if scope.kind != "main":
                    raise PermissionError("Private conversations must be opened from the main session")
                conversation = args["conversation"]
                if not isinstance(conversation, str):
                    raise ValueError("Expected a conversation string")
                if conversation not in {item["conversation"] for item in self.private_listing()}:
                    return ToolResult("This conversation is not in this round's list", error=True, cost_usd=0)
            else:
                if (scope.kind != "dm" or scope.platform != "x" or args.get("conversation_id") != scope.conversation_id or
                        args.get("recipient_id") != scope.user_id):
                    raise PermissionError("X DM conversation must be fixed by the core")
                conversation = scope.conversation_id
            if max_cost <= 0:
                return ToolResult("Insufficient budget", error=True, cost_usd=0)
            result = self.chat.read(conversation, count, max_cost)
            if call.name == "x_dm_open" and not result.error:
                data = {"read": len(result.events),
                        "earlier_unread": bool(self.chat.read_state(conversation)["segments"]),
                        "message": "This conversation will be processed after this session ends"}
                if isinstance(result.data, dict) and result.data.get("budget_insufficient"):
                    data["budget_insufficient"] = True
                    data["message"] += "; insufficient budget to continue reading"
                return ToolResult(data, cost_usd=result.cost_usd, events=result.events)
            return result
        images = args.get("images", [])
        if not isinstance(images, list) or not all(isinstance(item, str) and item for item in images):
            raise ValueError("Images must be a list of drawing IDs")
        if call.name in {"x_post", "x_reply", "x_dm_reply"} and not images and not args.get("text", "").strip():
            raise ValueError("Text is required without images")
        if "target_id" in args and not re.fullmatch(r"[0-9]+", args["target_id"]):
            raise ValueError("Invalid X target ID")
        if call.name in {"x_read_timeline", "x_search"}:
            count = args["count"]
            low = 10 if call.name == "x_search" else 5
            if isinstance(count, bool) or not isinstance(count, int) or not low <= count <= 20:
                raise ValueError("Invalid X count")
        if call.name == "x_search" and (not args["query"].strip() or len(args["query"]) > 400):
            raise ValueError("Invalid X query")
        target = args.get("recipient_id") if call.name == "x_dm_reply" else args.get("target_id")
        if call.name == "x_dm_reply" and (scope.kind != "dm" or scope.platform != "x" or target != scope.user_id or
                                          args.get("conversation_id") != scope.conversation_id or
                                          not re.fullmatch(r"[0-9]+", str(target))):
            raise PermissionError("X DM recipient must be fixed by the core")
        if call.name == "x_dm_reply":
            return self.chat.send(call, scope)
        path = "/2/tweets"
        method = "POST" if spec.writes else "GET"
        params: Json | None = None
        body: Json | None = None
        if call.name in {"x_post", "x_reply"}:
            body = {"text": args.get("text", "")}
            if call.name == "x_reply":
                body["reply"] = {"in_reply_to_tweet_id": target}
        elif call.name == "x_repost":
            path = f"/2/users/{self.account_id}/retweets"
            body = {"tweet_id": target}
        elif call.name == "x_read_timeline":
            path = f"/2/users/{self.account_id}/timelines/reverse_chronological"
            params = {"max_results": args["count"], "exclude": "retweets", "tweet.fields": TWEET_FIELDS}
        else:
            path = "/2/tweets/search/recent"
            params = {"query": args["query"] + " -is:retweet", "max_results": args["count"], "tweet.fields": TWEET_FIELDS}
        uploaded_cost = 0.0
        outbound_started = False
        try:
            cost = self.price(call) - len(images) * self.prices["media_upload"]
            if images:
                media_ids, uploaded_cost = self._upload_media(images, "tweet_image")
                body["media"] = {"media_ids": media_ids}
                if not args.get("text"):
                    body.pop("text", None)
            outbound_started = True
            with (nullcontext() if spec.writes else _read_cost(0.0, cost)):
                result = self.client.request(method, path, params=params, body=body)
                data = result.get("data")
                if call.name in {"x_post", "x_reply"}:
                    key = "id"
                    if not isinstance(data, dict) or not isinstance(data.get(key), str) or not data[key]:
                        raise XError(200, "unparsable response from X", path=path, unparsable=True)
                    return ToolResult({key: data[key]}, cost_usd=cost + uploaded_cost, target_ids=(data[key],))
                if call.name == "x_repost":
                    key = "retweeted"
                    if not isinstance(data, dict) or data.get(key) is not True:
                        raise XError(200, "unparsable response from X", path=path, unparsable=True)
                    return ToolResult({"reposted": True}, cost_usd=cost)
                items = _items(result)
                posts = [{"id": item["id"], "author": f"x:{item['author_id']}", "created_at": item["created_at"],
                          "text": quoted(f"x:{item['author_id']}", item["created_at"], item["id"], unescape(item["text"])),
                          "media": post_media(item)} for item in items]
                return _read_result(posts, items, len(items) * self.prices["post_read"])
        except XError as error:
            if images and outbound_started:
                uncertain = error.status is None or error.status >= 500 or 200 <= error.status < 300
                error.cost_usd = uploaded_cost + (cost if uncertain else 0)
            error.writes = spec.writes and outbound_started
            error.target = target
            error.person = target if call.name == "x_dm_reply" else None
            raise
        except (KeyError, TypeError) as error:
            failure = XError(200, "unparsable response from X", path=path, unparsable=True)
            failure.writes, failure.target = spec.writes, target
            failure.person = target if call.name == "x_dm_reply" else None
            raise failure from None

    def classify_error(self, err: Exception) -> BackoffSignal:
        now = aware(self.clock())
        if not isinstance(err, XError):
            return BackoffSignal("unknown", says=f"unexpected adapter error ({type(err).__name__})", outcome="unknown")
        text = err.says.casefold()
        kind = "none"
        until = None
        outcome = "not_sent"
        if err.status == 429:
            try:
                reset = datetime.fromtimestamp(float(err.headers["x-rate-limit-reset"]), timezone.utc)
                seconds = min(3600, max(60, (reset - now).total_seconds()))
            except (KeyError, ValueError, OverflowError, OSError):
                seconds = 900
            kind, until = "global_pause", now + timedelta(seconds=seconds)
        elif err.status == 402 or any(word in text for word in ("credit", "usagecap", "payment required")):
            kind, until = "global_pause", now + timedelta(hours=1)
            log.info("action=x_out_of_credits")
        elif err.status == 401 or err.auth_failed:
            kind, until = "global_pause", now + timedelta(hours=1)
            log.info("action=x_auth_failed")
        elif err.unparsable:
            kind, outcome = ("unknown", "unknown") if err.writes else ("none", "not_sent")
        elif err.status == 403 and "mentioned or are the author" in text:
            kind = "permanent"
        elif err.status == 403 and "duplicate" in text:
            pass
        elif err.status in {400, 403} and any(word in text for word in ("too long", "shorter")):
            pass
        elif err.status == 403 and any(word in text for word in ("blocked", "not visible", "protected", "not accepting",
                                                               "cannot send", "unable to send", "not allowed to send", "recipient")):
            kind, until = "target_stop", now + timedelta(hours=self.settings.get("target_stop_hours", 24))
        elif err.status in {404, 410} or (err.status == 403 and any(word in text for word in ("deleted", "does not exist", "not found"))):
            kind = "permanent"
        elif err.status == 403:
            kind = "unknown"
            if re.search(r"\bsuspend|\blocked\b", text):
                log.info("action=x_account_restricted")
        elif err.status is None or err.status >= 500:
            kind, outcome = ("unknown", "unknown") if err.writes else ("none", "not_sent")
        if kind in {"permanent", "target_stop"} and err.target is None:
            kind, until = "none", None
        return BackoffSignal(kind, err.target, until, err.status, err.says, outcome, err.person)

    def reconcile(self, attempt: Json, now: datetime) -> ReconcileResult:
        cost: float | None = None
        try:
            call = attempt["record"]["payload"]["call"]
            args = call["arguments"]
            name = call["name"]
            if name == "x_dm_reply":
                return self.chat.reconcile(args) if self.chat is not None else ReconcileResult("not_sent", cost_usd=0)
            attempted_at = _stamp(attempt["record"]["ts"])
            stamp = attempted_at - timedelta(minutes=1)
            start = query_time(stamp)
            path = f"/2/users/{self.account_id}/tweets"
            params: Json = {"start_time": start, "max_results": 10, "tweet.fields": "id,text,author_id,created_at,referenced_tweets,attachments"}
            if name == "x_repost":
                params["tweet.fields"] = "referenced_tweets"
            elif name not in {"x_post", "x_reply"}:
                return ReconcileResult("unknown")
            worst = 10 * self.prices["post_read"]
            with _read_cost(0.0, worst):
                result = self.client.request("GET", path, params=params)
                items = _items(result)
                cost = len(items) * self.prices["post_read"]
                if result.get("errors"):
                    return ReconcileResult("unknown", cost_usd=cost)
                for item in items:
                    if name == "x_repost":
                        found = any(ref.get("type") == "retweeted" and ref.get("id") == args["target_id"] for ref in item.get("referenced_tweets", []))
                    elif name == "x_reply":
                        found = (_stamp(item["created_at"]) >= stamp and any(
                            ref.get("type") == "replied_to" and ref.get("id") == args["target_id"]
                            for ref in item.get("referenced_tweets", [])))
                    elif name == "x_post":
                        found = _normalized_text(item.get("text", "")) == _normalized_text(args.get("text", ""))
                    if name in {"x_post", "x_reply"} and not args.get("text", "").strip() and args.get("images"):
                        attachments = item.get("attachments")
                        attached = any(attachments.values()) if isinstance(attachments, dict) else bool(attachments)
                        own = item.get("author_id") == self.account_id
                        found = own and attached and _stamp(item["created_at"]) >= attempted_at
                        if name == "x_reply":
                            found = found and any(ref.get("type") == "replied_to" and ref.get("id") == args["target_id"]
                                                  for ref in item.get("referenced_tweets", []))
                    if found:
                        return ReconcileResult("sent", item["id"], cost)
                return ReconcileResult("not_sent", cost_usd=cost)
        except XError as error:
            return ReconcileResult("unknown", cost_usd=error.cost_usd)
        except Exception:
            return ReconcileResult("unknown", cost_usd=cost)

    def conversation_done(self, scope: Scope) -> None:
        if self.chat is not None and scope.kind == "dm" and scope.platform == "x":
            if (scope.conversation_id in self.data.get("browser_chat", {}).get("conversations", {})
                    and scope.conversation_id not in self.chat.data["conversations"]):
                # Opening a browser-only conversation does not require an API read receipt.
                return
            self.chat.mark_read(scope)
