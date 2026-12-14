"""Normalize X Web timeline entries without treating nested posts as new entries."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
import json
import re
from typing import Iterator
from urllib.parse import unquote, urlsplit

from vessel.adapters.x import browser_selectors as selectors
from vessel.browser.types import BrowserError, PageSnapshot
from vessel.types import Json, aware


def _object(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _path(value: Json, *keys: str) -> Json:
    for key in keys:
        value = _object(value.get(key))
    return value


def _id(value: object) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]+", value) else None


def _payloads(snapshot: PageSnapshot, patterns: tuple[str, ...]) -> Iterator[tuple[str, Json]]:
    for response in snapshot.responses:
        if not 200 <= response.status < 300:
            continue
        try:
            path = urlsplit(response.url).path.rstrip("/")
            if path not in patterns and path.rsplit("/", 1)[-1] not in patterns:
                continue
            payload = json.loads(response.body)
        except (ValueError, RecursionError):
            continue
        if isinstance(payload, dict):
            yield path, payload


def extract_account_id(snapshot: PageSnapshot) -> str | None:
    for path, payload in _payloads(snapshot, (selectors.VIEWER, selectors.VERIFY_CREDENTIALS)):
        if path.endswith(selectors.VIEWER):
            user = _path(payload, "data", "viewer", "user_results", "result")
            identity = _id(user.get("rest_id"))
        else:
            identity = _id(payload.get("id_str"))
        if identity is not None:
            return identity
    match = re.fullmatch(r'u=([0-9]+)', unquote(snapshot.cookies.get("twid", "")).strip('"'))
    return match[1] if match else None


def _timestamp(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    try:
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            value = parsedate_to_datetime(raw)
        return aware(value).astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def _media(legacy: Json, post_id: str) -> list[Json]:
    items = _path(legacy, "extended_entities").get("media") or _path(legacy, "entities").get("media")
    result: list[Json] = []
    if not isinstance(items, list):
        return result
    for item in items:
        if not isinstance(item, dict):
            continue
        url, kind = item.get("media_url_https"), item.get("type")
        key = item.get("media_key") or item.get("id_str") or item.get("id")
        if (not isinstance(url, str) or not url.startswith(selectors.MEDIA_PREFIX)
                or kind not in ("photo", "video", "animated_gif") or type(key) not in (str, int) or not key):
            continue
        size = _path(item, "original_info") or _path(item, "sizes", "large")
        width, height = size.get("width", size.get("w")), size.get("height", size.get("h"))
        result.append({"kind": "x_post", "post_id": post_id, "media_key": str(key), "url": url,
                       "media_type": kind, "width": width if type(width) is int else 0,
                       "height": height if type(height) is int else 0})
    return result


def _unwrap(result: Json) -> Json:
    if result.get("__typename") == "TweetWithVisibilityResults":
        return _path(result, "tweet")
    return result


def _post(tweet: Json) -> Json | None:
    legacy = _path(tweet, "legacy") or tweet
    post_id = _id(tweet.get("rest_id")) or _id(tweet.get("id_str"))
    author = _id(_path(tweet, "core", "user_results", "result").get("rest_id")) or _id(legacy.get("user_id_str"))
    if not post_id or not author:
        return None
    note = _path(tweet, "note_tweet", "note_tweet_results", "result").get("text")
    text = note if isinstance(note, str) and note else legacy.get("full_text", legacy.get("text", ""))
    if not isinstance(text, str):
        return None
    return {"id": post_id, "author_id": author,
            "text": re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", unescape(text)),
            "media": _media(legacy, post_id)}


def _normalize(result: Json, kind: str, web_posts: Json) -> Json | None:
    tweet = _unwrap(result)
    legacy = _path(tweet, "legacy") or tweet
    if kind != "mentions" and "retweeted_status_result" in legacy:
        return None
    item = _post(tweet)
    if item is None:
        return None
    stamp = _timestamp(legacy.get("created_at"))
    if stamp is None:
        return None
    quote = _path(tweet, "quoted_status_result", "result")
    quote_id = _id(legacy.get("quoted_status_id_str"))
    if not quote and quote_id:
        quote = _path(web_posts, quote_id)
    quoted = _post(_unwrap(quote))
    item.update(created_at=stamp, conversation_id=_id(legacy.get("conversation_id_str")) or item["id"],
                in_reply_to_status_id=_id(legacy.get("in_reply_to_status_id_str")),
                context=[{"relation": "quoted", **quoted}] if quoted else [])
    return item


def _instructions(payload: Json) -> Iterator[Json]:
    # X nests instructions at different depths for home, search and notifications.
    stack: list[object] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if isinstance(node.get("instructions"), list):
                yield from (item for item in node["instructions"] if isinstance(item, dict))
            else:
                stack.extend(reversed(node.values()))
        elif isinstance(node, list):
            stack.extend(reversed(node))


def _graphql_posts(payload: Json) -> Iterator[Json]:
    for instruction in _instructions(payload):
        action = instruction.get("type") or instruction.get("__typename")
        if action == "TimelineAddEntries":
            entries = instruction.get("entries")
        elif action == "TimelineAddToModule":
            entries = instruction.get("moduleItems")
        else:
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            content = _path(entry, "content") or entry
            items = content.get("items")
            for child in (items if isinstance(items, list) else [content]):
                if not isinstance(child, dict):
                    continue
                item = _path(child, "item") or child
                yield _path(item, "itemContent", "tweet_results", "result")


def _web_posts(payload: Json, posts: Json) -> Iterator[Json]:
    # Prefer the timeline order: globalObjects can also include quoted originals.
    ordered: list[str] = []
    for instruction in _instructions(_path(payload, "timeline")):
        entries = _path(instruction, "addEntries").get("entries", instruction.get("entries"))
        if not isinstance(entries, list):
            continue
        for entry in entries:
            tweet = _path(_object(entry), "content", "item", "content", "tweet")
            identity = _id(tweet.get("id"))
            if not identity:
                identity = _id(str(_object(entry).get("entryId", "")).removeprefix("tweet-"))
            if identity:
                ordered.append(identity)
    for identity in ordered or posts:
        yield _path(posts, identity)


def parse_tweets(snapshot: PageSnapshot, *, kind: str) -> list[Json]:
    posts: dict[str, Json] = {}
    captured = False
    for _, payload in _payloads(snapshot, selectors.DATA_PATTERNS[kind]):
        captured = True
        web_posts = _path(payload, "globalObjects", "tweets") if kind == "mentions" else {}
        results = _web_posts(payload, web_posts) if web_posts else _graphql_posts(payload)
        for result in results:
            item = _normalize(result, kind, web_posts)
            if item is not None:
                posts.setdefault(item["id"], item)
    if not captured:
        raise BrowserError("unparsable", says="No X data response was captured")
    return list(posts.values())
