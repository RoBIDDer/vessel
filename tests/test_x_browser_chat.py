"""Offline browser X Chat, the private inbox boundary and browser/API handover."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import timedelta
import hashlib
import json
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes.browser import (
    ACCOUNT, AUTHOR, SETTINGS, FakeBrowserDriver, capture, mentions, platform, snapshot, timeline, tweet,
)
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, settings
from tests.test_sessions import reply
from tests.test_x_chat import CONVERSATION, ENV, PNG, SCOPE, conversations, platform as api_platform, public, send
from vessel.adapters import build_adapter
from vessel.adapters.x import XBrowserAdapter, XHybridAdapter, browser_selectors as selectors
from vessel.adapters.x.chat import api_conversation
from vessel.browser.cdp_driver import MAX_BODY
from vessel.browser.types import BrowserError, PageSnapshot
from vessel.config import ConfigError, adapter_config
from vessel.core.incoming import IncomingImages
from vessel.core.state import StateStore
from vessel.types import (
    ChatResult, FetchedImage, Json, OpenedConversation, ReconcileResult, Scope, ToolCall, ToolResult,
)

MAIN = Scope("main")
OTHER = ACCOUNT + ":1000004"
UNTIL = NOW + timedelta(hours=2)
OPEN = ToolCall("open", "x_dm_open", {"conversation": CONVERSATION, "count": 2})
MORE = ToolCall("more", "x_dm_read_more", {"count": 1})
IMAGE = {"kind": "x_chat", "source": "browser", "conversation_id": CONVERSATION, "event_id": "uuid-1",
         "index": 0, "width": 20, "height": 30}
VIEW = ToolCall("view", "image_view", {"kind": "x_chat", "source": "browser"})
DMS = {"streams": ["dms"]}


def route(conversation: str = CONVERSATION) -> str:
    return selectors.CHAT_CONVERSATION_URL.format(conversation=api_conversation(conversation))


def inbox(*items: Json) -> PageSnapshot:
    return snapshot(url=selectors.CHAT_URL, evaluated={"locked": False, "items": list(items)})


def listing(conversation: str = CONVERSATION, preview: str = "preview", **extra: object) -> Json:
    return {"conversation": conversation, "href": "/i/chat/" + api_conversation(conversation),
            "preview": preview, "unread": True, **extra}


def row(identity: str = "uuid-1", *, own: bool = False, text: str = "example body",
        images: int = 0, **extra: object) -> Json:
    return {"id": identity, "own": own, "status": "sent", "text": text, "time_text": NOW.isoformat(),
            "images": [{"width": 20, "height": 30, "index": index} for index in range(images)], **extra}


def thread(*rows: Json, conversation: str = CONVERSATION) -> PageSnapshot:
    return snapshot(url=route(conversation), evaluated={"locked": False, "messages": list(rows),
        "url_path": "/i/chat/" + api_conversation(conversation)})


def media(data: bytes = PNG) -> PageSnapshot:
    return snapshot(url=route(), evaluated={"data_b64": base64.b64encode(data).decode("ascii"),
                                            "mime": "image/jpeg", "width": 20, "height": 30})


def attempt(text: str = "reply", images: list[str] | None = None) -> Json:
    return {"record": {"ts": NOW.isoformat(), "payload": {"call": asdict(send(text, images))}}}


def locked() -> PageSnapshot:
    return snapshot(url=selectors.CHAT_URL, evaluated={"locked": True})


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("writes", [True, False])
def test_factory_chat_switch_and_tool_contracts(tmp_path: Path, enabled: bool, writes: bool) -> None:
    options = {**SETTINGS, "allow_writes": writes}
    if not enabled:
        options["browser_chat"] = False
    config = adapter_config("x", options)
    assert config["browser_chat"] is enabled
    bot = build_adapter("x", config, tmp_path, FakeTransport([]))
    assert isinstance(bot, XBrowserAdapter) and (bot.chat is not None) is enabled
    assert bot.streams == (("mentions", "dms") if enabled else ("mentions",))
    tools = {tool.name: tool for tool in bot.public_tools() + bot.conversation_tools()}
    assert ("x_dm_open" in tools) is enabled and ("x_dm_read_more" in tools) is enabled
    assert ("x_dm_reply" in tools) is (writes and enabled)
    for name, tool in tools.items():
        if name.startswith("x_dm_"):
            assert tool.price_usd == 0 and tool.parameters["additionalProperties"] is False
            assert tool.writes == (name == "x_dm_reply")
            if tool.writes:
                assert tool.parameters["properties"]["images"]["maxItems"] == 4
            else:
                assert tool.parameters["properties"]["count"] == {"type": "integer", "minimum": 1}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bad", [None, "false", 1, 0, [], {}])
def test_browser_chat_boolean_only(bad: object) -> None:
    for options in (SETTINGS, {**settings(), **SETTINGS}):
        with pytest.raises(ConfigError, match="X browser_chat must be boolean"):
            adapter_config("x", {**options, "browser_chat": bad})
    with pytest.raises(ConfigError):
        adapter_config("x", settings(browser_chat=True))


def test_reconcile_treats_pending_status_as_unknown() -> None:
    driver = FakeBrowserDriver([thread(row("p-1", own=True, text="reply", status="pending"))])
    bot = platform(driver)
    assert bot.reconcile(attempt("reply"), NOW) == ReconcileResult("unknown", cost_usd=0.0)


def test_inbox_requests_route_allowed() -> None:
    req_page = snapshot(url=selectors.CHAT_URL + "/requests", evaluated={
        "locked": False, "url_path": "/i/chat/requests", "items": [listing(OTHER)]})
    driver = FakeBrowserDriver([inbox(), req_page, thread(row("req-route-1"), conversation=OTHER)])
    bot = platform(driver)
    result = bot.poll({"streams": ["dms"], "data": bot.data})
    assert len(result.events) == 1 and result.events[0].event_id == "req-route-1"
    assert result.events[0].text.startswith("[message request] ")


def test_inbox_filters_preview_hash_and_request_first_reply() -> None:
    entries = [listing(name) for name in ("dm-grok-bot-item-1", "dm-cold-inbox-suggestion-1", "group",
                                          "1:2:3", "1:2", "1000002:1000002", "1000002-1000003")]
    unread = inbox(*entries, listing(ACCOUNT + ":1000005", testid="dm-grok-bot-item-1000005"),
                   listing(ACCOUNT + ":1000006", testid="dm-cold-inbox-suggestion-1000006"),
                   listing(ACCOUNT + ":1000007", unread=False), listing(ACCOUNT + ":1000008", href="/i/chat/1-2"),
                   listing(OTHER))
    request = inbox(listing())
    messages = thread(row(own=False, images=1), row("self", own=True))
    driver = FakeBrowserDriver([unread, request, messages, unread, request, unread, inbox(listing(preview="changed")),
                                thread(row(), row("uuid-2")), thread(row("receipt", own=True, text="reply"))])
    bot = platform(driver)
    checkpoint = Mock()
    bot.media_checkpoint = checkpoint
    data: Json = {}
    first = bot.poll({**DMS, "data": data})
    assert first.cost_usd == 0 and checkpoint.called and bot.data is data
    private, = first.events
    assert private.kind == "dm" and private.conversation_id == CONVERSATION and private.author_id == AUTHOR
    assert private.text == "[message request] example body" and private.created_at == NOW
    assert private.raw == {"message_request": True, "media": [IMAGE]}
    entry, = bot.private_listing()
    assert entry == {"conversation": OTHER, "participant": "1000004", "newest_at": NOW.isoformat(),
                     "earlier_unread": False}
    assert data["browser_chat"]["listing"][0]["fingerprint"] == hashlib.sha256(b"preview").hexdigest()
    assert "preview" not in json.dumps(data) and "example body" not in json.dumps(data)
    for call, choice in zip(driver.calls, (selectors.CHAT_DROPDOWN_UNREAD, selectors.CHAT_DROPDOWN_REQUESTS)):
        assert call["url"] == selectors.CHAT_URL and call["wait_patterns"] == ()
        assert call["capture_patterns"] == (selectors.GRAPHQL, selectors.VERIFY_CREDENTIALS)
        assert [step.selector for step in call["steps"] if step.action == "click"] == [
            selectors.CHAT_DROPDOWN_TRIGGER, choice]
        assert all(step.optional for step in call["steps"] if step.action == "click")
        assert "shadowRoot" in call["evaluate"] and "dm-conversation-item-" in call["evaluate"]
    assert driver.calls[2]["url"] == route() and "getBoundingClientRect" in driver.calls[2]["evaluate"]
    assert not bot.poll(DMS).events and len(driver.calls) == 5
    assert [item.event_id for item in bot.poll(DMS).events] == ["uuid-2"]
    assert data["browser_chat"]["seen_requests"][CONVERSATION] == ["uuid-1", "uuid-2"]
    assert not any(step.commit or step.selector == selectors.CHAT_ACCEPT_BUTTON for step in driver.executed)
    assert bot.execute(send(), SCOPE).data == {"id": "receipt"}
    accept, = [step for step in driver.executed if step.selector == selectors.CHAT_ACCEPT_BUTTON]
    assert accept.action == "click" and accept.optional and not accept.commit
    assert not data["browser_chat"]["conversations"][CONVERSATION]["is_request"]


def test_ten_changed_requests_per_poll_without_starving_older_requests() -> None:
    ids = [f"{ACCOUNT}:{1000020 + index}" for index in range(12)]
    requests = inbox(*(listing(identity) for identity in ids))
    pages = [thread(row(f"uuid-{index}"), conversation=identity) for index, identity in enumerate(ids)]
    driver = FakeBrowserDriver([inbox(), requests, *pages[:10], inbox(), requests, *pages[10:]])
    bot = platform(driver)
    assert [item.conversation_id for item in bot.poll(DMS).events] == ids[:10]
    assert len(driver.calls) == 12
    assert [item.conversation_id for item in bot.poll(DMS).events] == ids[10:]
    assert not driver.pages and not any(step.commit for step in driver.executed)


def test_failed_request_sweep_does_not_advance_seen_ids() -> None:
    requests = inbox(listing(), listing(OTHER))
    driver = FakeBrowserDriver([inbox(), requests, thread(row()), BrowserError("timeout"),
                                inbox(), requests, thread(row()), thread(row("uuid-2"), conversation=OTHER)])
    bot = platform(driver)
    with pytest.raises(BrowserError):
        bot.poll(DMS)
    assert not bot.chat.data["seen_requests"]
    assert len(bot.poll(DMS).events) == 2


def test_request_in_both_filters_is_private_and_not_redelivered_after_acceptance() -> None:
    driver = FakeBrowserDriver([inbox(listing()), inbox(listing()), thread(row()),
                                thread(row("out", own=True, text="reply")),
                                inbox(listing(preview="updated")), inbox(), thread(row(), row("new"))])
    bot = platform(driver)
    assert bot.poll(DMS).events[0].raw["message_request"] and not bot.private_listing()
    bot.execute(send(), SCOPE)
    bot.poll(DMS)
    assert bot.execute(OPEN, MAIN).data["messages"] == 1
    assert [item.event_id for item in bot.unclaimed_events()] == ["new"]


def test_missing_filter_never_treats_all_chats_as_requests() -> None:
    driver = FakeBrowserDriver([inbox(), replace(inbox(listing()), skipped_steps=(2,))])
    bot = platform(driver)
    assert not bot.poll(DMS).events
    assert len(driver.calls) == 2 and not bot.chat.data["seen_requests"]


def test_open_checkpoint_restart_earlier_pages_and_virtualized_rows() -> None:
    messages = thread(row("old"), row("middle"), row(), row("mine", own=True), row("new"), row("new"))
    driver = FakeBrowserDriver([inbox(listing()), inbox(), messages, inbox(), inbox(),
                                thread(row("middle"), row(), row("new")), thread(row("old"), row("middle")),
                                inbox(listing()), inbox(), inbox(listing(preview="new preview")), inbox()])
    bot = platform(driver)
    bot.poll(DMS)
    assert bot.execute(ToolCall("open", "x_dm_open", {"conversation": OTHER, "count": 1}), MAIN).error
    with pytest.raises(PermissionError):
        bot.execute(OPEN, SCOPE)
    assert len(driver.calls) == 2
    saved: list[Json] = []
    bot.media_checkpoint = lambda: saved.append(deepcopy(bot.data))
    result = bot.execute(OPEN, MAIN, max_cost=0)
    assert result == ToolResult({"opened": True, "messages": 2, "earlier_unread": True}, cost_usd=0,
                                opened=(OpenedConversation(CONVERSATION, AUTHOR),))
    assert "example body" not in str(result)
    restart = platform(driver)
    restart.data = json.loads(json.dumps(saved[-1]))
    state = restart.chat.data["conversations"][CONVERSATION]
    assert state["seen_ids"] == ["uuid-1", "new"] and state["pending_ids"] == ["old", "middle"]
    received = restart.unclaimed_events()
    assert [item.event_id for item in received] == ["uuid-1", "new"]
    restart.acknowledge_events(received[:1])
    assert restart.unclaimed_events() == received[1:]
    restart.acknowledge_events(received)
    assert restart.unclaimed_events() == ()
    restart.poll(DMS)
    assert restart.private_listing()[0]["earlier_unread"] is True
    for expected, pending in (("middle", ["old"]), ("old", [])):
        result = restart.execute(MORE, SCOPE)
        assert result.cost_usd == 0 and [item.event_id for item in result.events] == [expected]
        assert restart.unclaimed_events() == result.events
        restart.acknowledge_events(result.events)
        assert state["pending_ids"] == pending
        scroll = driver.calls[-1]["steps"][-1]
        assert (scroll.action, scroll.selector, scroll.optional) == ("scroll_top", selectors.CHAT_MESSAGE_SCROLLER, True)
    assert not restart.private_listing() and restart.execute(OPEN, MAIN).error
    restart.poll(DMS)
    assert not restart.private_listing()
    restart.poll(DMS)
    assert restart.private_listing()[0]["earlier_unread"] is False
    assert not driver.pages


def test_seen_ids_fifo_cap() -> None:
    bot = platform(FakeBrowserDriver([thread(*(row(str(i)) for i in range(503)))]))
    assert len(bot.execute(ToolCall("read", "x_dm_read_more", {"count": 510}), SCOPE).events) == 503
    assert bot.chat.data["conversations"][CONVERSATION]["seen_ids"] == [str(i) for i in range(3, 503)]


@pytest.mark.parametrize("bad", [0, True, -1, 1.2, "2"])
def test_invalid_count_does_not_visit_conversation(bad: object) -> None:
    driver = FakeBrowserDriver([inbox(listing()), inbox()])
    bot = platform(driver)
    bot.poll(DMS)
    for call, scope in ((OPEN, MAIN), (MORE, SCOPE)):
        with pytest.raises(ValueError):
            bot.execute(replace(call, arguments={**call.arguments, "count": bad}), scope)
    assert len(driver.calls) == 2


@pytest.mark.parametrize("scope", [MAIN, Scope("dm", "other", CONVERSATION, AUTHOR),
    Scope("group", "x", CONVERSATION), Scope("dm", "x", OTHER, AUTHOR),
    Scope("dm", "x", "1:2", "2"), Scope("dm", "x", "1000002-1000003", AUTHOR),
    Scope("dm", "x", CONVERSATION + "/more", AUTHOR), Scope("dm", "x", CONVERSATION, ACCOUNT)])
@pytest.mark.parametrize("tool", [MORE, send()])
def test_invalid_scope_is_rejected_before_navigation(scope: Scope, tool: ToolCall) -> None:
    driver = FakeBrowserDriver([])
    with pytest.raises(PermissionError):
        platform(driver).execute(tool, scope)
    assert not driver.calls


@pytest.mark.parametrize("override", [{"recipient_id": "1000004"}, {"conversation_id": OTHER},
                                      {"user_id": AUTHOR}, {"target_id": AUTHOR}, {"conversation": OTHER}])
@pytest.mark.parametrize("tool", [MORE, send()])
def test_forged_arguments_cannot_change_scope(override: Json, tool: ToolCall) -> None:
    driver = FakeBrowserDriver([])
    with pytest.raises((PermissionError, ValueError)):
        platform(driver).execute(replace(tool, arguments={**tool.arguments, **override}), SCOPE)
    assert not driver.calls


@pytest.mark.parametrize("text,count", [("reply", 0), ("reply", 4), ("", 1)])
def test_reply_confirmation_and_steps(text: str, count: int) -> None:
    previous = row("old", own=True, text=text, images=count)
    receipt = row("new", own=True, text=text, images=count)
    driver = FakeBrowserDriver([thread(previous, receipt, row("other"))], preflights=(thread(previous),))
    bot = platform(driver)
    bot.media_source = Mock(return_value=(PNG, "image/png"))
    call = send(text, [f"drawing-{index}" for index in range(count)])
    assert bot.execute(call, SCOPE, max_cost=0) == ToolResult({"id": "new"}, cost_usd=0)
    assert bot.media_source.call_count == count and driver.calls[0]["url"] == route()
    steps = driver.executed
    assert all(step.selector != selectors.CHAT_ACCEPT_BUTTON for step in steps)
    assert [step.action for step in steps if step.selector == selectors.CHAT_TEXTAREA] == [
        "wait_selector", "insert_text" if text else "click"]
    assert sum(step.commit for step in steps) == 1 and steps[-1].commit
    assert steps[-1].selector == selectors.CHAT_SEND_BUTTON and "before_ids" in steps[-1].preflight_evaluate
    if count:
        attach, = [step for step in steps if step.action == "attach_files"]
        assert attach.selector == selectors.CHAT_FILE_INPUT and len(attach.files) == count
        assert all(file.data == PNG and file.mime == "image/png" for file in attach.files)
        assert steps[-2].action == "wait_selector" and steps[-2].selector == selectors.CHAT_ATTACHMENT_PREVIEW
    assert not bot.transport.calls


@pytest.mark.parametrize("args", [{}, {"text": " "}, {"text": 1}, {"images": "bad"}, {"images": [None]},
                                  {"images": [" "]}, {"images": ["id"] * 5}])
def test_invalid_content_rejected(args: Json) -> None:
    driver = FakeBrowserDriver([])
    bot = platform(driver)
    call = ToolCall("write", "x_dm_reply", args)
    with pytest.raises(ValueError):
        bot.execute(call, SCOPE)
    assert bot.validate(send(images=["x"] * 5))
    assert not driver.calls


def test_readonly_and_dry_run_do_not_touch_browser_or_drawings() -> None:
    driver = FakeBrowserDriver([])
    with pytest.raises(ValueError, match="disabled"):
        platform(driver, allow_writes=False).execute(send(), SCOPE)
    bot = platform(driver)
    bot.dry_run = True
    source = Mock()
    bot.media_source = source
    assert bot.execute(send(images=["id"]), SCOPE) == ToolResult({"dry_run": True}, cost_usd=0)
    assert not source.called and not driver.calls


@pytest.mark.parametrize("page,kind", [
    (snapshot(url=route(), cookies={}), "auth"),
    (snapshot(url=route(), cookies={"twid": "u=" + AUTHOR}), "auth"),
    (snapshot(capture("Viewer", {"data": {"viewer": {"user_results": {"result": {"rest_id": AUTHOR}}}}}),
              url=route()), "auth"),
    (thread(conversation=OTHER), "unparsable"), (snapshot(url=route() + "0"), "unparsable"),
    (snapshot(url=route(), evaluated={"url_path": "/i/chat/1-2"}), "unparsable"),
    (snapshot(url="https://x.example.invalid/i/chat/1000002-1000003"), "unparsable"),
])
def test_preflight_stops_wrong_account_or_conversation(page: PageSnapshot, kind: str) -> None:
    driver = FakeBrowserDriver([thread()], preflights=(page,))
    with pytest.raises(BrowserError) as caught:
        platform(driver).execute(send(), SCOPE)
    assert caught.value.kind == kind and not caught.value.committed and not driver.executed


@pytest.mark.parametrize("page", [
    snapshot(url=selectors.CHAT_URL + "/pin"), snapshot(url="https://x.example.invalid/messages/pin"),
    snapshot(url=route(), text="Enter your passcode"), snapshot(url=route(), title="Unlock your messages"),
    snapshot(url=route(), text="CREATE A PASSCODE"), snapshot(url=route(), text="Enter passcode"),
    snapshot(url=route(), html="Passcode required"), locked(),
])
def test_pin_lock_never_types_and_only_pauses_private_tools(page: PageSnapshot) -> None:
    driver = FakeBrowserDriver([page, mentions(tweet()), snapshot(timeline("HomeTimeline", tweet())), inbox(), inbox()])
    bot = platform(driver)
    with pytest.raises(BrowserError) as caught:
        bot.execute(send(), SCOPE)
    error = caught.value
    assert error.kind == "chat_locked" and "unlock it manually" in str(error) and not driver.executed
    signal = bot.classify_error(error)
    assert signal.kind == "none" and signal.outcome == "not_sent"
    assert bot.data["browser_chat_paused_until"] == UNTIL.isoformat() and "browser_paused_until" not in bot.data
    assert not bot.conversation_tools() and not any(spec.name == "x_dm_open" for spec in bot.public_tools())
    assert bot.poll({}).events[0].kind == "mention"
    assert bot.execute(ToolCall("home", "x_read_timeline", {"count": 5}), MAIN).cost_usd == 0
    bot.clock = lambda: UNTIL
    assert bot.conversation_tools() and bot.poll(DMS).cost_usd == 0
    assert "browser_chat_paused_until" not in bot.data and not driver.pages


def test_locked_poll_preserves_mentions_and_cursor_without_api() -> None:
    driver = FakeBrowserDriver([mentions(tweet()), locked()])
    bot = platform(driver)
    result = bot.poll({"cursor": json.dumps({"mentions": "5", "dm": "9"})})
    assert [item.kind for item in result.events] == ["mention"]
    assert json.loads(result.cursor) == {"mentions": "2000001", "dm": "9"}
    assert "browser_chat_paused_until" in bot.data and not driver.executed


@pytest.mark.parametrize("hybrid", [True, False])
def test_private_quota_does_not_lose_already_read_mentions(tmp_path: Path, hybrid: bool) -> None:
    driver = FakeBrowserDriver([mentions(tweet()), inbox()])
    transport = FakeTransport([])
    browser = platform(driver, transport, max_operations_per_wake=2)
    bot = XHybridAdapter(browser, adapter(tmp_path, transport, **ENV)) if hybrid else browser
    result = bot.poll({})
    assert result.events[0].kind == "mention" and json.loads(result.cursor)["mentions"] == "2000001"
    assert not transport.calls and "browser_paused_until" not in bot.data


@pytest.mark.parametrize("page", [
    thread(), thread(row(own=True, status="sending", text="reply")), thread(row(own=True, status="failed")),
    thread(row(own=True, text="different")), thread(row(text="reply")), snapshot(url=route()),
    thread(row("old", own=True, text="reply")), thread(conversation=OTHER), locked(),
])
def test_no_new_confirmed_row_after_commit_is_ambiguous(page: PageSnapshot) -> None:
    driver = FakeBrowserDriver([page], preflights=(thread(row("old", own=True, text="reply")),))
    bot = platform(driver)
    with pytest.raises(BrowserError) as caught:
        bot.execute(send(), SCOPE)
    assert caught.value.committed and bot.classify_error(caught.value).outcome == "unknown"
    assert sum(step.commit for step in driver.executed) == 1
    assert bot.chat.data["conversations"][CONVERSATION]["before_send"]["ids"] == ["old"]


@pytest.mark.parametrize("page,status", [
    (thread(row(own=True, text="  example  &amp;   reply  ")), "sent"),
    (thread(row(text="example & reply")), "not_sent"),
    (thread(row(own=True, text="other")), "not_sent"),
    (thread(row(own=True, text="example & reply", status="failed")), "not_sent"),
    (thread(row(own=True, text="example & reply", status="sending")), "unknown"),
    (thread(row(own=True, text="example & reply", time_text=(NOW - timedelta(hours=1)).isoformat())), "not_sent"),
    (thread(), "not_sent"), (thread(conversation=OTHER), "unknown"), (locked(), "unknown"),
    (snapshot(url=route(), evaluated={}), "unknown"), (BrowserError("timeout"), "unknown"),
])
def test_reconcile_uses_only_sent_outgoing_rows(page: PageSnapshot | BrowserError, status: str) -> None:
    driver = FakeBrowserDriver([page])
    bot = platform(driver)
    result = bot.reconcile(attempt("example & reply"), NOW)
    assert result == ReconcileResult(status, "uuid-1" if status == "sent" else None, 0.0)
    assert not any(step.commit or step.action == "click" for step in driver.executed)


@pytest.mark.parametrize("kind", ["auth", "challenge", "rate_limited"])
def test_reconcile_propagates_platform_blocks(kind: str) -> None:
    bot = platform(FakeBrowserDriver([BrowserError(kind)]))
    with pytest.raises(BrowserError) as caught:
        bot.reconcile(attempt(), NOW)
    assert caught.value.kind == kind


@pytest.mark.parametrize("recent,images", [(True, 1), (True, 0), (False, 1)])
def test_reconcile_pure_image_requires_recent_attachment(recent: bool, images: int) -> None:
    when = NOW if recent else NOW - timedelta(seconds=10)
    bot = platform(FakeBrowserDriver([thread(row(own=True, text="", images=images, time_text=when.isoformat()))]))
    result = bot.reconcile(attempt("", ["picture"]), NOW + timedelta(minutes=3))
    assert result.status == ("sent" if recent and images else "not_sent")


@pytest.mark.parametrize("with_new", [False, True])
def test_same_text_before_send_is_not_a_receipt_after_restart(with_new: bool) -> None:
    old = row("old", own=True, text="reply")
    driver = FakeBrowserDriver([BrowserError("timeout", committed=True)], preflights=(thread(old),))
    bot = platform(driver)
    saved: list[Json] = []
    bot.media_checkpoint = lambda: saved.append(deepcopy(bot.data))
    with pytest.raises(BrowserError):
        bot.execute(send(), SCOPE)
    assert saved[-1]["browser_chat"]["conversations"][CONVERSATION]["before_send"]["ids"] == ["old"]
    restart = platform(driver)
    restart.data = saved[-1]
    driver.pages.append(thread(old, row("new", own=True, text="reply")) if with_new else thread(old))
    expected = ReconcileResult("sent", "new", 0) if with_new else ReconcileResult("not_sent", cost_usd=0)
    assert restart.reconcile(attempt(), NOW + timedelta(minutes=3)) == expected
    assert sum(step.commit for step in driver.executed) == 1


@pytest.mark.parametrize("failure", [BrowserError("timeout", committed=True), thread()])
@pytest.mark.parametrize("found", [True, False])
def test_core_restarts_pending_browser_reply_without_resending(
        runtime: RuntimeFactory, failure: PageSnapshot | BrowserError, found: bool) -> None:
    driver = FakeBrowserDriver([mentions(), inbox(), inbox(listing()), thread(row()), failure])
    run = runtime(adapter=platform(driver), script=[ChatResult(), reply("x_dm_reply", text="reply")])
    run.engine.run(NOW)
    saved = StateStore(run.data_dir).data
    pending, = saved["attempts"].values()
    assert pending["status"] == "pending_reconciliation" and pending["scope"] == SCOPE.key
    assert pending["record"]["payload"]["call"]["arguments"]["conversation_id"] == CONVERSATION
    assert sum(step.commit for step in driver.executed) == 1
    restarted = runtime(adapter=platform(driver), data_dir=run.data_dir)
    driver.pages.append(thread(row(own=True, text="reply")) if found else thread())
    restarted.engine.sessions.recover(NOW + timedelta(hours=3))
    assert not restarted.store.data["attempts"] and not driver.pages
    assert bool(restarted.store.data["completed_actions"]) is found
    assert sum(step.commit for step in driver.executed) == 1


def test_private_image_references_are_stable_and_scoped_by_index() -> None:
    incoming = IncomingImages()
    assert incoming.register(IMAGE) == incoming.register(dict(IMAGE)) == "x1"
    assert incoming.register({**IMAGE, "index": 1}) == "x2"
    assert incoming.register({**IMAGE, "source": "api", "media_hash_key": "0"}) == "x3"
    assert incoming.register({**IMAGE, "event_id": "uuid-2"}) == "x4"


@pytest.mark.parametrize("original", [False, True])
def test_browser_image_verified_from_bytes_not_page_metadata(original: bool) -> None:
    driver = FakeBrowserDriver([media()])
    bot = platform(driver)
    assert bot.fetch_image(IMAGE, original=original) == FetchedImage(PNG, "image/png", "photo", None, 0.0, 1, 1)
    call, = driver.calls
    assert call["url"] == route() and not bot.transport.calls
    assert all(marker in call["evaluate"] for marker in (
        "data-dm-message-row", "uuid-1", "avatar", "blob:", "await fetch(img.src)", str(MAX_BODY), "data_b64"))


@pytest.mark.parametrize("change", [{"conversation_id": "1:2"}, {"conversation_id": "1000002-1000003"},
    {"event_id": '"]'}, {"event_id": ""}, {"event_id": None}, {"index": -1}, {"index": True}, {"index": "1"}])
def test_invalid_media_locator_never_enters_script(change: Json) -> None:
    driver = FakeBrowserDriver([])
    with pytest.raises(BrowserError):
        platform(driver).fetch_image({**IMAGE, **change})
    assert not driver.calls


@pytest.mark.parametrize("case", ["missing", "base64", "magic", "truncated", "oversize", "wrong-thread"])
def test_rejects_invalid_image_data(case: str) -> None:
    page = {"missing": snapshot(url=route(), evaluated={}), "base64": snapshot(url=route(), evaluated={"data_b64": "!?"}),
            "magic": media(b"not an image"), "truncated": media(PNG[:12]),
            "wrong-thread": replace(media(), url=route(OTHER))}.get(case)
    if case == "oversize":
        page = media(PNG.ljust(MAX_BODY + 1, b"x"))
    with pytest.raises(BrowserError) as caught:
        platform(FakeBrowserDriver([page])).fetch_image(IMAGE)
    assert caught.value.kind == "unparsable" and caught.value.cost_usd == 0


def test_heartbeat_open_archives_before_private_view_and_sticker_save(
        runtime: RuntimeFactory, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, transport, crypto = api_platform(tmp_path / "keys", monkeypatch, [])
    driver = FakeBrowserDriver([mentions(), inbox(listing(preview="private-preview-marker")), inbox(),
                                thread(row(text="private-body-marker", images=1)), media()])
    bot = XHybridAdapter(platform(driver, transport), api)
    run = runtime(adapter=bot, script=[reply("x_dm_open", **OPEN.arguments), ChatResult(),
                                      reply("image_view", ref="x1"),
                                      reply("sticker_save", ref="x1", name="frame", shows="A frame",
                                            use_when="Framing a picture"), ChatResult()])
    archive = run.ledger.root / SCOPE.bucket / "2026-12-04.jsonl"
    saved: list[bool] = []
    run.provider.before_chat = lambda: saved.append(archive.exists())
    result = run.engine.run(NOW)
    assert result.sessions == 2 and result.new_events == 1 and saved == [False, True, True, True, True]
    assert json.loads(archive.read_text(encoding="utf-8"))["payload"]["event_id"] == "uuid-1"
    for messages, _, _ in run.provider.calls[:2]:
        assert "private-body-marker" not in json.dumps(messages) and "private-preview-marker" not in json.dumps(messages)
    assert "private-body-marker [image x1]" in json.dumps(run.provider.calls[2][0])
    drawing = run.engine.drawings.resolve("frame")
    assert run.engine.drawings.image(drawing["id"]) == (PNG, "image/png")
    assert not bot.unclaimed_events() and not run.store.data["pending"] and not transport.calls and not crypto.calls


def test_hybrid_browser_first_all_private_operations_zero_api(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, transport, crypto = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([mentions(tweet()), inbox(listing()), inbox(), thread(row(), row("two"), row("three")),
                                thread(row()), thread(row("receipt", own=True, text="reply")), media(),
                                thread(row("receipt", own=True, text="reply"))])
    bot = XHybridAdapter(platform(driver, transport), api)
    tools = bot.public_tools() + bot.conversation_tools()
    assert bot.streams == ("mentions", "dms") and len(tools) == len({tool.name for tool in tools})
    assert {tool.name for tool in tools if tool.name.startswith("x_dm_")} == {OPEN.name, MORE.name, send().name}
    assert all(bot.price(call) == 0 for call in (OPEN, MORE, send(), VIEW))
    paid = ToolCall("test", "image_view", {"kind": "x_chat"})
    assert bot.price(paid) == bot.api.price(paid)
    assert bot.poll({}).events[0].kind == "mention" and len(bot.private_listing()) == 1
    assert bot.execute(OPEN, MAIN).data["messages"] == 2
    assert len(bot.unclaimed_events()) == 2
    bot.acknowledge_events(bot.unclaimed_events())
    assert bot.execute(MORE, SCOPE).events[0].event_id == "uuid-1"
    bot.acknowledge_events(bot.unclaimed_events())
    assert bot.execute(send(), SCOPE) == ToolResult({"id": "receipt"}, cost_usd=0)
    assert bot.fetch_image(IMAGE).data == PNG
    assert bot.reconcile(attempt(), NOW) == ReconcileResult("sent", "receipt", 0.0)
    bot.conversation_done(SCOPE)
    assert not bot.private_listing() and not bot.unclaimed_events()
    assert not driver.pages and not transport.calls and not crypto.calls


def test_pin_failover_uses_encrypted_api_while_public_stays_free_and_resumes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    api, transport, crypto = api_platform(tmp_path, monkeypatch, [public(), conversations(), response({"data": {}})])
    driver = FakeBrowserDriver([mentions(tweet()), locked(), snapshot(timeline("HomeTimeline", tweet())),
                                mentions(tweet("2000002")), thread(row(own=True, text="reply"))])
    bot = XHybridAdapter(platform(driver, transport), api)
    result = bot.poll({})
    assert result.events[0].kind == "mention" and result.cost_usd == 0
    assert "/2/chat/conversations?" in transport.calls[-1][1]
    assert bot.data["browser_chat_paused_until"] == UNTIL.isoformat() and "browser_paused_until" not in bot.data
    assert caplog.text.count("action=x_browser_chat_failover_to_api") == 1
    assert all(bot.price(call) == api.price(call) for call in (OPEN, MORE, send(), VIEW))
    assert bot.execute(send(), SCOPE).data == {"message_id": "fake-message-1"}
    assert crypto.counter == 1 and transport.calls[-1][0] == "POST" and transport.calls[-1][1].endswith("/messages")
    read = ToolCall("read", "x_read_timeline", {"count": 5})
    assert bot.price(read) == bot.execute(read, MAIN).cost_usd == 0
    assert bot.poll({"streams": ["mentions"]}).cost_usd == 0 and len(transport.calls) == 3
    bot.clock = lambda: UNTIL
    assert bot.price(send()) == 0 and bot.execute(send(), SCOPE).data == {"id": "uuid-1"}
    assert "browser_chat_paused_until" not in bot.data and not driver.pages and len(transport.calls) == 3


@pytest.mark.parametrize("kind", ["chat_locked", "timeout", "unavailable", "auth", "challenge", "rate_limited",
                                  "unparsable"])
def test_precommit_same_call_fallback_is_scoped_and_preserves_budget(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    api, transport, _ = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([BrowserError(kind)])
    bot = XHybridAdapter(platform(driver, transport), api)
    execute = Mock(return_value=ToolResult({"message_id": "api"}, cost_usd=0.01))
    monkeypatch.setattr(api, "execute", execute)
    assert bot.execute(send(), SCOPE, max_cost=2) == execute.return_value
    execute.assert_called_once_with(send(), SCOPE, max_cost=2)
    assert not driver.executed and not transport.calls
    assert ("browser_chat_paused_until" in bot.data) is (kind == "chat_locked")
    assert ("browser_paused_until" in bot.data) is (kind != "chat_locked")


@pytest.mark.parametrize("kind", ["timeout", "chat_locked"])
def test_hybrid_open_fallback_requires_api_listing(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    api, transport, _ = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([inbox(listing()), inbox(), BrowserError(kind)])
    bot = XHybridAdapter(platform(driver, transport), api)
    bot.poll(DMS)
    execute = Mock(return_value=ToolResult({"read": 1}))
    monkeypatch.setattr(api, "execute", execute)
    assert bot.execute(OPEN, MAIN).error and not execute.called
    monkeypatch.setattr(api, "private_listing", lambda: [{"conversation": CONVERSATION}])
    assert bot.execute(OPEN, MAIN) == execute.return_value
    execute.assert_called_once()


def test_api_only_listing_after_cooldown_can_still_be_opened(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, transport, _ = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([])
    bot = XHybridAdapter(platform(driver, transport), api)
    monkeypatch.setattr(api, "private_listing", lambda: [{"conversation": CONVERSATION, "participant": AUTHOR}])
    execute = Mock(return_value=ToolResult({"read": 1}, cost_usd=0.01))
    monkeypatch.setattr(api, "execute", execute)
    assert bot.execute(OPEN, MAIN, max_cost=1) == execute.return_value
    execute.assert_called_once_with(OPEN, MAIN, max_cost=1)
    assert not driver.calls and not transport.calls


def test_request_first_reply_accepts_once_through_api_after_pin_lock(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api, transport, crypto = api_platform(tmp_path, monkeypatch, [
        public(), public(), response({}), response({"data": {}})])
    driver = FakeBrowserDriver([inbox(), inbox(listing()), thread(row()), locked()])
    bot = XHybridAdapter(platform(driver, transport), api)
    assert bot.poll(DMS).events[0].raw["message_request"]
    assert not transport.calls
    assert bot.execute(send(), SCOPE).data == {"message_id": "fake-message-1"}
    posts = [url for method, url, *_ in transport.calls if method == "POST"]
    assert len(posts) == 2 and posts[0].endswith(f"/{AUTHOR}/accept") and posts[1].endswith("/messages")
    assert crypto.counter == 1 and not any(step.commit for step in driver.executed)
    assert not api.chat.data["requests"] and not bot.browser.chat.data["conversations"][CONVERSATION]["is_request"]


@pytest.mark.parametrize("cooling", [True, False])
def test_hybrid_scope_checks_and_write_gates_also_apply_to_api(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cooling: bool) -> None:
    api, transport, _ = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([])
    bot = XHybridAdapter(platform(driver, transport), api)
    if cooling:
        bot._pause_browser_chat(NOW)
    with pytest.raises(PermissionError):
        bot.execute(send(), Scope("dm", "x", OTHER, AUTHOR))
    with pytest.raises(PermissionError):
        bot.execute(replace(send(), arguments={"conversation_id": OTHER, "text": "reply"}), SCOPE)
    bot.dry_run = True
    assert bot.execute(send(), SCOPE) == ToolResult({"dry_run": True}, cost_usd=0)
    bot.browser.allow_writes = False
    assert not any(tool.writes for tool in bot.public_tools() + bot.conversation_tools())
    with pytest.raises(ValueError, match="disabled"):
        bot.execute(send(), SCOPE)
    assert not transport.calls and not driver.calls


@pytest.mark.parametrize("failure", [BrowserError("timeout", committed=True),
                                    BrowserError("chat_locked", committed=True), thread()])
def test_hybrid_never_replays_ambiguous_send_and_waits_for_evidence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BrowserError | PageSnapshot) -> None:
    api, transport, crypto = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([failure, thread(row(own=True, text="reply"))])
    bot = XHybridAdapter(platform(driver, transport), api)
    with pytest.raises(BrowserError) as caught:
        bot.execute(send(), SCOPE)
    signal = bot.classify_error(caught.value)
    assert signal.kind == "none" and signal.outcome == "unknown" and caught.value.committed
    assert bot.reconcile(attempt(), NOW).status == "unknown"
    bot.clock = lambda: UNTIL
    assert bot.reconcile(attempt(), UNTIL) == ReconcileResult("sent", "uuid-1", 0.0)
    assert "browser_chat_paused_until" not in bot.data and "browser_paused_until" not in bot.data
    assert sum(step.commit for step in driver.executed) == 1 and not transport.calls and not crypto.calls


@pytest.mark.parametrize("failure", [locked(), BrowserError("timeout")])
def test_hybrid_reconcile_and_media_fallback_only_with_required_evidence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: PageSnapshot | BrowserError) -> None:
    api, transport, _ = api_platform(tmp_path, monkeypatch, [])
    driver = FakeBrowserDriver([failure, failure])
    bot = XHybridAdapter(platform(driver, transport), api)
    check = Mock(return_value=ReconcileResult("sent", "api-id", 0.01))
    fetch = Mock(return_value=FetchedImage(PNG, "image/png", "photo", cost_usd=0.02))
    monkeypatch.setattr(api, "reconcile", check)
    monkeypatch.setattr(api, "fetch_image", fetch)
    assert bot.reconcile(attempt(), NOW) == check.return_value
    assert ("browser_chat_paused_until" in bot.data) is isinstance(failure, PageSnapshot)
    assert ("browser_paused_until" in bot.data) is isinstance(failure, BrowserError)
    bot.clock = lambda: UNTIL
    source = {**IMAGE, "media_hash_key": "fictional-key"}
    assert bot.fetch_image(source, original=True) == fetch.return_value
    fetch.assert_called_once_with(source, original=True)
    assert check.call_count == 1 and not driver.pages


def test_browser_image_without_api_locator_never_uses_fallback(tmp_path: Path) -> None:
    transport = FakeTransport([])
    bot = XHybridAdapter(platform(FakeBrowserDriver([locked()]), transport), adapter(tmp_path, transport, **ENV))
    with pytest.raises(BrowserError) as caught:
        bot.fetch_image(IMAGE)
    assert caught.value.kind == "chat_locked" and not transport.calls


@pytest.mark.parametrize("failure", [locked(), BrowserError("unavailable")])
def test_oauth_without_chat_keys_remains_usable_until_browser_cools(
        tmp_path: Path, failure: PageSnapshot | BrowserError) -> None:
    driver = FakeBrowserDriver([thread(row(own=True, text="reply")), failure])
    transport = FakeTransport([])
    bot = XHybridAdapter(platform(driver, transport), adapter(tmp_path, transport))
    assert bot.api.chat is None and bot.streams == ("mentions", "dms")
    assert bot.execute(send(), SCOPE).cost_usd == 0 and bot.poll(DMS).cost_usd == 0
    for call, scope in ((OPEN, MAIN), (MORE, SCOPE), (send(), SCOPE)):
        result = bot.execute(call, scope)
        assert result.error and "unavailable" in result.data and result.cost_usd == 0
    assert bot.reconcile(attempt(), NOW).status == "unknown"
    assert not transport.calls and len(driver.calls) == 2


def test_hybrid_merges_and_acknowledges_both_inboxes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([])
    driver = FakeBrowserDriver([inbox(listing()), inbox(), thread(row())])
    bot = XHybridAdapter(platform(driver, transport), adapter(tmp_path, transport, **ENV))
    bot.poll(DMS)
    api_entry = {"conversation": api_conversation(CONVERSATION), "participant": AUTHOR, "earlier_unread": True}
    monkeypatch.setattr(bot.api, "private_listing", lambda: [api_entry, {"conversation": OTHER}])
    assert [entry["conversation"] for entry in bot.private_listing()] == [CONVERSATION, OTHER]
    assert bot.private_listing()[0]["earlier_unread"] is False
    bot.execute(OPEN, MAIN)
    api_events = [event(identity, kind="dm", conversation=CONVERSATION, author=AUTHOR) for identity in ("uuid-1", "api-2")]
    bot.api.chat.data["received"] = [{**asdict(item), "created_at": NOW.isoformat()} for item in api_events]
    merged = bot.unclaimed_events()
    assert [item.event_id for item in merged] == ["uuid-1", "api-2"]
    assert merged[0].text == "example body"
    bot._pause_browser_chat(NOW)
    assert bot.private_listing()[0]["earlier_unread"] is True
    assert bot.unclaimed_events() == tuple(api_events)
    bot.acknowledge_events(merged)
    assert not bot.api.unclaimed_events() and not bot.browser.unclaimed_events()
    assert not transport.calls
