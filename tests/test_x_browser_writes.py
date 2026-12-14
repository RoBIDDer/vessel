"""Offline X browser writes, scoped targets, receipts and crash recovery."""

from __future__ import annotations

from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.browser import (
    ACCOUNT, AUTHOR, COOKIES, IMAGE, FakeBrowserDriver, capture, mentions, platform, snapshot, timeline, tweet,
)
from tests.fakes.guards import ExampleGuard
from tests.test_sessions import reply
from vessel.adapters.x import browser_selectors as selectors
from vessel.adapters.x.browser_parse import (
    parse_create_friendship, parse_create_retweet, parse_create_tweet, parse_favorite_tweet, parse_tweets,
)
from vessel.browser.types import BrowserError, BrowserFile, BrowserStep, PageSnapshot
from vessel.types import ChatResult, Json, ReconcileResult, Scope, ToolCall, ToolResult

POST = "2000001"
CREATED = "2000008"
ARGS = {
    "x_post": {"text": "Example & test"},
    "x_reply": {"target_id": POST, "text": "Example reply"},
    "x_repost": {"target_id": POST},
    "x_like": {"target_id": POST},
    "x_follow": {"user_id": AUTHOR},
}
CREATED_PAGE = snapshot(capture("CreateTweet", {
    "data": {"create_tweet": {"tweet_results": {"result": {"rest_id": CREATED}}}}}))
REPOST_PAGE = snapshot(capture("CreateRetweet", {
    "data": {"create_retweet": {"retweet_results": {"result": {"rest_id": CREATED}}}}}))
LIKE_PAGE = snapshot(capture("FavoriteTweet", {"data": {"favorite_tweet": "Done"}}))
FOLLOW_PAGE = snapshot(capture(selectors.CREATE_FRIENDSHIP_WEB, {"id_str": AUTHOR}))


def attempt(name: str, **args: object) -> Json:
    return {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": name, "arguments": args or ARGS[name]}}}}


def results(run: SimpleNamespace) -> list[Json]:
    return [json.loads(message["content"]) for message in run.provider.calls[-1][0] if message["role"] == "tool"]


def test_browser_write_contracts_and_unlimited_default() -> None:
    driver = FakeBrowserDriver([LIKE_PAGE] * 32)
    bot = platform(driver)
    tools = {tool.name: tool for tool in bot.public_tools() if tool.writes}
    assert bot.can_reconcile and bot.allow_writes and set(tools) == set(ARGS)
    for name, tool in tools.items():
        assert tool.price_usd == 0 and tool.parameters["additionalProperties"] is False
        assert tool.target_arg == (None if name == "x_post" else "user_id" if name == "x_follow" else "target_id")
        assert tool.parameters["required"] == ([tool.target_arg] if tool.target_arg else [])
        if name in {"x_post", "x_reply"}:
            assert tool.parameters["properties"]["images"] == {
                "type": "array", "maxItems": 4, "items": {"type": "string"}}
    for _ in range(32):
        assert bot.execute(ToolCall("like", "x_like", ARGS["x_like"]), Scope("main")).data == {"liked": True}
    assert bot.browser.operations_used == 32 and not bot.transport.calls


@pytest.mark.parametrize("name", ["x_post", "x_reply"])
@pytest.mark.parametrize("text,count", [("plain", 0), ("mixed", 4), ("", 2)])
def test_compose_steps_and_images(name: str, text: str, count: int) -> None:
    driver = FakeBrowserDriver([CREATED_PAGE])
    bot = platform(driver)
    source = Mock(return_value=(b"fake image", "image/png"))
    bot.media_source = source
    images = [f"d-{n}" for n in range(count)]
    args = {"target_id": POST} if name == "x_reply" else {}
    if text:
        args["text"] = text
    if images:
        args["images"] = images
    result = bot.execute(ToolCall("write", name, args), Scope("main"))
    assert result == ToolResult({"id": CREATED}, cost_usd=0.0, target_ids=(CREATED,))
    request, = driver.calls
    assert request["url"] == (selectors.COMPOSE_URL if name == "x_post" else selectors.STATUS_URL.format(post_id=POST))
    assert request["wait_patterns"] == ("/CreateTweet",)
    steps = driver.executed
    assert steps[0] == BrowserStep("wait_selector", selectors.TEXTAREA)
    assert steps[1] == BrowserStep("insert_text" if text else "click", selectors.TEXTAREA, text=text)
    assert [call.args[0] for call in source.call_args_list] == images
    if images:
        files = tuple(BrowserFile(f"{identity}.png", "image/png", b"fake image") for identity in images)
        assert steps[2:-1] == [BrowserStep("attach_files", selectors.FILE_INPUT, files=files),
                               BrowserStep("wait_selector", selectors.ATTACHMENT_PREVIEW)]
    else:
        assert len(steps) == 3
    button = selectors.POST_BUTTON if name == "x_post" else selectors.REPLY_BUTTON
    assert steps[-1] == BrowserStep("click", button, commit=True)
    assert not any(step.commit for step in steps[:-1])


@pytest.mark.parametrize("name,args", [
    ("x_post", {"text": " "}), ("x_post", {"images": ["d"] * 5}), ("x_post", {"images": ["d"]}),
    ("x_post", {"images": "d"}), ("x_post", {"images": [None]}), ("x_reply", {"target_id": POST, "images": []}),
    ("x_reply", {"target_id": 123, "text": "example"}), ("x_repost", {"target_id": "../example"}),
    ("x_like", {"target_id": ""}), ("x_like", {"target_id": POST, "user_id": AUTHOR}),
    ("x_follow", {"user_id": ACCOUNT}), ("x_follow", {"user_id": "abc"}),
])
def test_invalid_writes_do_not_open_page(name: str, args: Json) -> None:
    driver = FakeBrowserDriver([])
    with pytest.raises(ValueError):
        platform(driver).execute(ToolCall("write", name, args), Scope("main"))
    assert not driver.calls


@pytest.mark.parametrize("name,page,key,marker,already,patterns", [
    ("x_like", LIKE_PAGE, "liked", "unlike", "already_liked", ("/FavoriteTweet",)),
    ("x_repost", REPOST_PAGE, "reposted", "unretweet", "already_reposted", ("/CreateRetweet",)),
    ("x_follow", FOLLOW_PAGE, "followed", AUTHOR + "-unfollow", "already_following",
     (selectors.CREATE_FRIENDSHIP_WEB, "/CreateFriendship")),
])
def test_actions_and_already_active_preflight(name: str, page: PageSnapshot, key: str, marker: str,
                                              already: str, patterns: tuple[str, ...]) -> None:
    driver = FakeBrowserDriver([page, snapshot(html=f'<button data-testid="{marker}"></button>')])
    bot = platform(driver)
    call = ToolCall("write", name, ARGS[name])
    assert bot.execute(call, Scope("main")) == ToolResult({key: True}, cost_usd=0)
    request, = driver.calls
    assert request["wait_patterns"] == patterns
    assert request["url"] == (selectors.USER_URL.format(user_id=AUTHOR) if name == "x_follow"
                              else selectors.STATUS_URL.format(post_id=POST))
    assert driver.executed[-1].commit and driver.executed[-1].action == "click"
    assert (AUTHOR if name == "x_follow" else POST) in driver.executed[0].selector
    if name == "x_repost":
        assert len(driver.executed) == 2 and not driver.executed[0].commit
        assert driver.executed[1].selector == selectors.RETWEET_CONFIRM
    else:
        assert len(driver.executed) == 1
    driver.executed.clear()
    assert bot.execute(call, Scope("main")) == ToolResult({key: True, already: True}, cost_usd=0)
    assert not driver.executed and len(driver.calls) == 2


@pytest.mark.parametrize("name", ARGS)
def test_read_only_private_scope_and_wrong_account_never_write(name: str) -> None:
    driver = FakeBrowserDriver([snapshot(cookies={"twid": "u=" + AUTHOR})])
    call = ToolCall("write", name, ARGS[name])
    readonly = platform(driver, allow_writes=False)
    assert not any(tool.writes for tool in readonly.public_tools())
    with pytest.raises(ValueError):
        readonly.execute(call, Scope("main"))
    bot = platform(driver)
    with pytest.raises(PermissionError):
        bot.execute(call, Scope("dm", "x"))
    assert not driver.calls
    with pytest.raises(BrowserError) as caught:
        bot.execute(call, Scope("main"))
    assert caught.value.kind == "auth" and not caught.value.committed and not driver.executed


@pytest.mark.parametrize("source", ["mention", "quoted", "timeline", "search"])
def test_core_limits_follow_to_current_authors(runtime: RuntimeFactory, source: str) -> None:
    incoming = tweet(author="1000004")
    if source == "quoted":
        incoming["quoted_status_result"] = {"result": tweet("2000005")}
    pages = [mentions(tweet() if source == "mention" else incoming)]
    script = [reply("x_follow", user_id="1000099")]
    if source in {"timeline", "search"}:
        pages.append(snapshot(timeline("HomeTimeline" if source == "timeline" else "SearchTimeline", tweet())))
        script.append(reply("x_read_timeline", count=5) if source == "timeline"
                      else reply("x_search", count=10, query="example"))
    driver = FakeBrowserDriver([*pages, FOLLOW_PAGE])
    run = runtime(adapter=platform(driver, browser_chat=False), script=[*script, reply("x_follow", user_id=AUTHOR), ChatResult()])
    assert run.engine.run(NOW).main_completed
    output = results(run)
    assert output[0]["error"] and "Target is not present" in output[0]["data"]
    assert output[-1]["data"] == {"followed": True}
    assert len(driver.executed) == 1 and driver.calls[-1]["url"] == selectors.USER_URL.format(user_id=AUTHOR)


@pytest.mark.parametrize("name,page", [("x_reply", CREATED_PAGE), ("x_like", LIKE_PAGE), ("x_repost", REPOST_PAGE)])
def test_core_enforces_post_context(runtime: RuntimeFactory, name: str, page: PageSnapshot) -> None:
    driver = FakeBrowserDriver([mentions(tweet()), page])
    run = runtime(adapter=platform(driver, browser_chat=False), script=[
        reply(name, **{**ARGS[name], "target_id": "2000099"}), reply(name, **ARGS[name]), ChatResult()])
    assert run.engine.run(NOW).main_completed
    denied, allowed = results(run)
    assert denied["error"] and "Target is not present" in denied["data"] and not allowed["error"]
    assert sum(step.commit for step in driver.executed) == 1


def test_dry_run_and_guards_skip_browser_steps(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(tweet())])
    run = runtime(adapter=platform(driver, browser_chat=False), dry_run=True, guards=[ExampleGuard()], script=[
        reply("x_post", text="blocked-example"), *(reply(name, **args) for name, args in ARGS.items()), ChatResult()])
    assert run.engine.run(NOW).main_completed
    output = results(run)
    assert output[0]["error"] and "guard rejected" in output[0]["data"]
    assert [item["data"] for item in output[1:]] == [{"dry_run": True}] * len(ARGS)
    assert not driver.executed and len(driver.calls) == 1


def test_context_distinguishes_post_ids_from_user_ids(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(tweet()), snapshot(timeline("SearchTimeline", tweet("2000003")))])
    run = runtime(adapter=platform(driver, browser_chat=False), script=[
        reply("x_follow", user_id=POST), reply("x_reply", target_id=AUTHOR, text="example"),
        reply("x_search", query="example", count=10), reply("x_follow", user_id="2000003"),
        reply("x_like", target_id=AUTHOR), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert [output["error"] for output in results(run)] == [True, True, False, True, True]
    assert not driver.executed and len(driver.calls) == 2


def test_preflight_rejects_missing_or_conflicting_cookie_even_with_viewer() -> None:
    viewer = capture("Viewer", {"data": {"viewer": {"user_results": {"result": {"rest_id": ACCOUNT}}}}})
    driver = FakeBrowserDriver([snapshot(viewer, cookies={}), snapshot(viewer, cookies={"twid": "u=" + AUTHOR})])
    bot = platform(driver)
    for _ in range(2):
        with pytest.raises(BrowserError) as caught:
            bot.execute(ToolCall("write", "x_post", ARGS["x_post"]), Scope("main"))
        assert caught.value.kind == "auth" and not caught.value.committed
    assert not driver.executed


def test_unrelated_buttons_are_not_idempotent_success() -> None:
    thread = ('<article><a href="/i/status/42"></a><button data-testid="unlike"></button></article>'
              f'<article><a href="/i/status/{POST}"></a><button data-testid="like"></button></article>')
    driver = FakeBrowserDriver([LIKE_PAGE, FOLLOW_PAGE], preflights=(
        snapshot(html=thread), snapshot(html='<button data-testid="1000004-unfollow"></button>')))
    bot = platform(driver)
    assert bot.execute(ToolCall("like", "x_like", ARGS["x_like"]), Scope("main")).data == {"liked": True}
    assert bot.execute(ToolCall("follow", "x_follow", ARGS["x_follow"]), Scope("main")).data == {"followed": True}
    assert len(driver.executed) == 2


def test_receipts_reject_ambiguous_success_and_accept_idempotent_results() -> None:
    assert parse_create_tweet(CREATED_PAGE) == CREATED
    assert parse_create_friendship(snapshot(capture("CreateFriendship", {
        "data": {"create_friendship": {"user_results": {"result": {"rest_id": AUTHOR}}}}})))
    assert parse_favorite_tweet(snapshot(capture("FavoriteTweet", {
        "errors": [{"code": 139, "message": "Already favorited this post"}]})))
    assert parse_create_retweet(snapshot(capture("CreateRetweet", {
        "errors": [{"message": "Already retweeted"}]})))
    bad = snapshot(capture("CreateTweet", {
        "data": {"create_tweet": {"tweet_results": {"result": {"rest_id": "bad"}}}}}))
    for parser in (parse_create_tweet, parse_favorite_tweet, parse_create_retweet, parse_create_friendship):
        with pytest.raises(BrowserError) as caught:
            parser(bad)
        assert caught.value.kind == "unparsable" and caught.value.committed


@pytest.mark.parametrize("code,message,kind", [
    (187, "Duplicate post", "none"), (186, "Post too long", "none"), (144, "Deleted post", "permanent"),
    (34, "Post not found", "permanent"), (136, "You are blocked", "target_stop"),
    (179, "Post not visible", "target_stop"), (88, "Limit", "global_pause"), (0, "Rate limit exceeded", "global_pause"),
])
def test_structured_graphql_errors(code: int, message: str, kind: str) -> None:
    page = snapshot(capture("CreateTweet", {"errors": [{"code": code, "message": message + " " + COOKIES["ct0"]}]}))
    bot = platform(FakeBrowserDriver([page]))
    with pytest.raises(BrowserError) as caught:
        bot.execute(ToolCall("write", "x_reply", ARGS["x_reply"]), Scope("main"))
    error = caught.value
    assert (error.status, error.code, error.committed) == (200, code, True)
    assert COOKIES["ct0"] not in str(error)
    signal = bot.classify_error(error)
    assert signal.kind == kind
    if kind == "global_pause":
        assert signal.until == NOW + timedelta(hours=2) and signal.outcome == "unknown"
    else:
        assert error.kind == "rejected" and signal.outcome == "not_sent"
        if kind != "none":
            assert signal.target == POST
        assert signal.until == (NOW + timedelta(hours=24) if kind == "target_stop" else None)


@pytest.mark.parametrize("name", ["x_post", "x_reply", "x_repost"])
@pytest.mark.parametrize("sent", [False, True])
def test_pending_write_recovered_on_next_wake(runtime: RuntimeFactory, name: str, sent: bool) -> None:
    if name == "x_repost":
        check_page = snapshot(timeline("TweetDetail", tweet(POST, retweeted=sent)))
    else:
        fields: Json = {"in_reply_to_status_id_str": POST} if name == "x_reply" else {}
        published = tweet(CREATED, author=ACCOUNT, **fields)
        check_page = snapshot(timeline("UserOriginalsTimeline" if name == "x_post" else "UserTweets",
                                       *([published] if sent else [])))
    driver = FakeBrowserDriver([mentions(tweet()), BrowserError("timeout", committed=True), check_page, mentions()])
    bot = platform(driver, browser_chat=False)
    action = reply(name, **ARGS[name])
    run = runtime(adapter=bot, script=[action])
    run.engine.run(NOW)
    pending, = run.store.data["attempts"].values()
    assert pending["status"] == "pending_reconciliation" and run.engine.sessions.blocked_scope(Scope("main"))
    run.provider.script.extend([action, ChatResult()] if sent else [ChatResult()])
    assert run.engine.run(NOW + timedelta(minutes=3)).main_completed
    if name == "x_repost":
        assert driver.calls[2]["url"] == selectors.STATUS_URL.format(post_id=POST)
        assert driver.calls[2]["wait_patterns"] == selectors.WAIT_PATTERNS["tweet_detail"]
    else:
        assert driver.calls[2]["url"] == selectors.USER_URL.format(user_id=ACCOUNT)
        assert driver.calls[2]["wait_patterns"] == selectors.WAIT_PATTERNS["user_tweets"]
    assert not run.store.data["attempts"] and not run.engine.sessions.blocked_scope(Scope("main"))
    assert sum(step.commit for step in driver.executed) == 1
    records = [json.loads(line) for line in (run.ledger.root / "public/2026-12-04.jsonl").read_text(
        encoding="utf-8").splitlines()]
    payload, = [record["payload"] for record in records if record["direction"] == "out"]
    if sent:
        assert payload["reconciled"] is True and payload["result"] == (None if name == "x_repost" else CREATED)
        assert run.store.data["completed_actions"]
    else:
        assert payload["delivered"] is False and payload["error"] and not run.store.data["completed_actions"]


@pytest.mark.parametrize("name", ["x_like", "x_repost", "x_follow"])
@pytest.mark.parametrize("source,expected", [
    ("active", "sent"), ("inactive", "not_sent"), ("html", "sent"), ("different", "unknown"), ("missing", "unknown"),
])
def test_target_state_reconciliation(name: str, source: str, expected: str) -> None:
    same = source != "different"
    active = source != "inactive"
    if name in {"x_like", "x_repost"}:
        field = "favorited" if name == "x_like" else "retweeted"
        response = timeline("TweetDetail", tweet(POST if same else CREATED, **{field: active}))
        marker = "unlike" if name == "x_like" else "unretweet"
        patterns = selectors.WAIT_PATTERNS["tweet_detail"]
    else:
        response = capture("UserByScreenName", {"data": {"user": {"result": {
            "rest_id": AUTHOR if same else ACCOUNT,
            "relationship_perspectives": {"following": active}}}}})
        marker = AUTHOR + "-unfollow"
        patterns = selectors.WAIT_PATTERNS["user_by_rest_id"]
    page = snapshot() if source == "missing" else (
        snapshot(html=f'<button data-testid="{marker}">') if source == "html" else snapshot(response))
    driver = FakeBrowserDriver([page])
    assert platform(driver).reconcile(attempt(name), NOW) == ReconcileResult(expected, cost_usd=0)
    assert driver.calls[0]["wait_patterns"] == patterns and not driver.executed


def test_reply_reconcile_falls_back_to_with_replies_timeline() -> None:
    posts_tab = snapshot(timeline("UserOriginalsTimeline"), url="https://x.com/example_bot")
    replies_tab = snapshot(
        timeline("UserRepliesTimeline", tweet(CREATED, author=ACCOUNT, in_reply_to_status_id_str=POST)),
        url="https://x.com/example_bot/with_replies",
    )
    driver = FakeBrowserDriver([posts_tab, replies_tab])
    assert platform(driver).reconcile(attempt("x_reply"), NOW) == ReconcileResult("sent", CREATED, 0.0)
    assert [call["url"] for call in driver.calls] == [
        selectors.USER_URL.format(user_id=ACCOUNT), "https://x.com/example_bot/with_replies"]


def test_profile_match_window_target_and_image_only() -> None:
    old = (NOW - timedelta(seconds=61)).isoformat()
    recent = (NOW - timedelta(seconds=60)).isoformat()
    own = tweet(CREATED, author=ACCOUNT, created_at=recent)
    repost = tweet("2000009", author=ACCOUNT, retweeted_status_result={"result": tweet("2000007")})
    page = snapshot(timeline("UserTweetsAndReplies", tweet(), repost, own))
    assert parse_tweets(page, kind="user_tweets")[1]["retweeted_target_id"] == "2000007"
    media = {"media": [IMAGE]}
    pages = [page, page, snapshot(timeline("UserTweets", tweet(author=ACCOUNT, created_at=old))),
             snapshot(timeline("UserTweets", tweet(author=ACCOUNT, created_at=recent, extended_entities=media))),
             snapshot(timeline("UserTweets", tweet(author=ACCOUNT, extended_entities=media))),
             snapshot(capture("UserTweets", {})), snapshot()]
    bot = platform(FakeBrowserDriver(pages))
    assert bot.reconcile(attempt("x_post"), NOW).status == "sent"
    assert bot.reconcile(attempt("x_reply"), NOW).status == "not_sent"
    assert bot.reconcile(attempt("x_post"), NOW).status == "not_sent"
    image_only = attempt("x_post", images=["d-1"])
    assert bot.reconcile(image_only, NOW).status == "not_sent"
    assert bot.reconcile(image_only, NOW).status == "sent"
    assert bot.reconcile(attempt("x_post"), NOW).status == "unknown"
    assert bot.reconcile(attempt("x_post"), NOW).status == "unknown"


def test_challenge_after_send_and_during_recovery_blocks_browser(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(), BrowserError("timeout", committed=True), snapshot(html="turnstile")])
    run = runtime(adapter=platform(driver, browser_chat=False), script=[reply("x_post", text="example")])
    run.engine.run(NOW)
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert run.engine.backoff.platform_paused("x", NOW + timedelta(minutes=3))
    assert run.store.data["attempts"] and not driver.executed[-1].optional
    final = FakeBrowserDriver([snapshot(title="Verify your identity")], preflights=(snapshot(),))
    with pytest.raises(BrowserError) as caught:
        platform(final).execute(ToolCall("write", "x_post", ARGS["x_post"]), Scope("main"))
    assert caught.value.kind == "challenge" and caught.value.committed
