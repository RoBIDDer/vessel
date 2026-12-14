"""Normalize X Web timelines, write receipts and target-specific state."""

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


def _errors(payload: Json, status: int, *, committed: bool, already: tuple[str, ...] = ()) -> bool:
    errors = payload.get("errors")
    if not errors:
        return False
    failures: list[BrowserError] = []
    for error in (errors if isinstance(errors, list) else [errors]):
        message = str(_object(error).get("message") or "Unrecognized X error")
        raw_code = _object(error).get("code")
        code = int(raw_code) if re.fullmatch(r"[0-9]{1,8}", str(raw_code)) else None
        text = message.casefold()
        if code == 88 or any(word in text for word in ("rate limit", "rate-limit", "too many requests")):
            kind = "rate_limited"
        elif code in {64, 326} or any(word in text for word in ("account is locked", "verify your identity", "captcha")):
            kind = "challenge"
        elif code in {32, 89, 215} or "not authenticated" in text:
            kind = "auth"
        elif (any(word in text for word in already) or code == 139 and "already favorited" in already
              or code == 327 and "already retweeted" in already):
            continue
        elif code in {34, 63, 136, 139, 144, 179, 186, 187, 327, 385} or any(word in text for word in (
                "duplicate", "too long", "deleted", "not found", "does not exist", "not visible", "invisible",
                "not authorized", "protected", "blocked", "cannot", "not allowed", "not permitted")):
            kind = "rejected"
        else:
            kind = "unparsable"
        failures.append(BrowserError(kind, says=message, code=code, status=status, committed=committed))
    if failures:
        priority = ("rate_limited", "challenge", "auth", "rejected", "unparsable")
        raise min(failures, key=lambda failure: priority.index(failure.kind))
    return True


def _payloads(snapshot: PageSnapshot, patterns: tuple[str, ...], *, committed: bool = False,
              already: tuple[str, ...] = (), identity_only: bool = False) -> Iterator[tuple[str, Json]]:
    for response in snapshot.responses:
        if response.status == 429 and not identity_only:
            raise BrowserError("rate_limited", "Rate limited by platform (HTTP 429)", status=429, committed=committed)
        try:
            path = urlsplit(response.url).path.rstrip("/")
            if path not in patterns and path.rsplit("/", 1)[-1] not in patterns:
                continue
            if response.status == 401 and not identity_only:
                raise BrowserError("auth", "X login expired", status=401, committed=committed)
            payload = json.loads(response.body)
        except (ValueError, RecursionError):
            continue
        if not isinstance(payload, dict):
            continue
        if not identity_only and _errors(payload, response.status, committed=committed, already=already):
            yield path, {"already": True}
        elif 200 <= response.status < 300:
            yield path, payload


def extract_account_id(snapshot: PageSnapshot) -> str | None:
    for path, payload in _payloads(snapshot, (selectors.VIEWER, selectors.VERIFY_CREDENTIALS), identity_only=True):
        if path.endswith(selectors.VIEWER):
            user = _path(payload, "data", "viewer", "user_results", "result")
            identity = _id(user.get("rest_id"))
        else:
            identity = _id(payload.get("id_str"))
        if identity is not None:
            return identity
    return cookie_account_id(snapshot)


def cookie_account_id(snapshot: PageSnapshot) -> str | None:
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
    if kind not in {"mentions", "user_tweets"} and "retweeted_status_result" in legacy:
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
    if kind == "user_tweets":
        original = _unwrap(_path(legacy, "retweeted_status_result", "result"))
        item["retweeted_target_id"] = (_id(original.get("rest_id")) or _id(original.get("id_str"))
                                       or _id(legacy.get("retweeted_status_id_str")))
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
        if kind == "user_tweets" and not any(_instructions(payload)):
            # An unexpected profile response is not evidence that a send failed.
            continue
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


def _receipt(snapshot: PageSnapshot, patterns: tuple[str, ...], already: tuple[str, ...] = ()) -> Json:
    payloads = list(_payloads(snapshot, patterns, committed=True, already=already))
    if not payloads:
        raise BrowserError("unparsable", "Missing X write receipt", committed=True)
    return payloads[-1][1]


def parse_create_tweet(snapshot: PageSnapshot) -> str:
    payload = _receipt(snapshot, (selectors.CREATE_TWEET,))
    result = _unwrap(_path(payload, "data", "create_tweet", "tweet_results", "result"))
    identity = _id(result.get("rest_id"))
    if not identity:
        raise BrowserError("unparsable", "Missing created post ID", committed=True)
    return identity


def parse_create_retweet(snapshot: PageSnapshot) -> bool:
    payload = _receipt(snapshot, (selectors.CREATE_RETWEET,), ("already retweeted", "already reposted"))
    created = _path(payload, "data", "create_retweet")
    result = _unwrap(_path(created, "retweet_results", "result") or _path(created, "tweet_results", "result"))
    if payload.get("already") is True or _id(result.get("rest_id")) or _id(created.get("rest_id")):
        return True
    raise BrowserError("unparsable", "Missing repost confirmation", committed=True)


def parse_favorite_tweet(snapshot: PageSnapshot) -> bool:
    payload = _receipt(snapshot, (selectors.FAVORITE_TWEET,), ("already favorited", "already liked"))
    if payload.get("already") is True or _path(payload, "data").get("favorite_tweet") == "Done":
        return True
    raise BrowserError("unparsable", "Missing like confirmation", committed=True)


def parse_create_friendship(snapshot: PageSnapshot) -> bool:
    payload = _receipt(snapshot, (selectors.CREATE_FRIENDSHIP_WEB, selectors.CREATE_FRIENDSHIP_GQL),
                       ("already following",))
    created = _path(payload, "data").get("create_friendship")
    user = _path(_object(created), "user_results", "result") or _object(created)
    if (payload.get("already") is True or _id(payload.get("id_str")) or created == "Done"
            or _id(user.get("rest_id")) or _id(user.get("id_str")) or user.get("following") is True):
        return True
    raise BrowserError("unparsable", "Missing follow confirmation", committed=True)


def _button_state(html: str, active: str, inactive: str) -> bool | None:
    buttons = set(re.findall(r"""\bdata-testid\s*=\s*["']([^"']+)["']""", html))
    if (active in buttons) == (inactive in buttons):
        return None
    return active in buttons


def _post_button(snapshot: PageSnapshot, target_id: str, action: str) -> bool | None:
    html = snapshot.html_excerpt
    articles = re.findall(r"<article\b.*?</article>", html, re.DOTALL)
    if articles:
        matches = [article for article in articles if re.search(rf"/status/{re.escape(target_id)}\b", article)]
        if not matches and (len(articles) != 1 or "/status/" in articles[0]):
            return None
        html = (matches or articles)[0]
    return _button_state(html, "un" + action, action)


def _tweet_state(snapshot: PageSnapshot, target_id: str, field: str, action: str) -> bool | None:
    for _, payload in _payloads(snapshot, (selectors.TWEET_DETAIL,)):
        direct = _path(payload, "data", "tweetResult", "result") or _path(payload, "data", "tweet_results", "result")
        for result in (direct, *_graphql_posts(payload)):
            tweet = _unwrap(result)
            if tweet.get("rest_id") == target_id:
                value = _path(tweet, "legacy").get(field)
                if isinstance(value, bool):
                    return value
    return _post_button(snapshot, target_id, action)


def parse_liked(snapshot: PageSnapshot, target_id: str) -> bool | None:
    return _tweet_state(snapshot, target_id, "favorited", "like")


def parse_reposted(snapshot: PageSnapshot, target_id: str) -> bool | None:
    return _tweet_state(snapshot, target_id, "retweeted", "retweet")


def parse_following(snapshot: PageSnapshot, user_id: str) -> bool | None:
    for _, payload in _payloads(snapshot, selectors.USER_PROFILE):
        user = _path(payload, "data", "user", "result")
        if user.get("rest_id") != user_id:
            continue
        for container in ("legacy", "relationship_perspectives"):
            value = _path(user, container).get("following")
            if isinstance(value, bool):
                return value
    return _button_state(snapshot.html_excerpt, f"{user_id}-unfollow", f"{user_id}-follow")
