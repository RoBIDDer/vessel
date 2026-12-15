"""Offline routing, billing, cooldown persistence and CLI checks for X fallback."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW, RuntimeFactory, event
from tests.fakes.browser import (
    ACCOUNT, AUTHOR, PHOTO, SETTINGS, FakeBrowserDriver, capture, mentions, platform, snapshot, timeline, tweet,
)
from tests.fakes.images import PNG
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import CLIENT, SECRET, adapter, post, settings
from tests.test_sessions import reply
from tests.test_x_browser_writes import ARGS, CREATED, CREATED_PAGE, FOLLOW_PAGE, LIKE_PAGE, POST, REPOST_PAGE, attempt
from vessel.adapters import build_adapter
from vessel.adapters.x import XHybridAdapter
from vessel.adapters.x.errors import XError
from vessel.browser.types import BrowserError, PageSnapshot
from vessel.config import ConfigError, InstanceConfig, adapter_config
from vessel.core.state import StateStore
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, FetchedImage, Json, PollResult, ReconcileResult, Scope, ToolCall, ToolResult

CHAT = {"chat_keys_env": "EXAMPLE_CHAT_KEYS", "chat_key_version_env": "EXAMPLE_CHAT_VERSION"}
FALLBACK = {**settings(), **SETTINGS}
UNTIL = NOW + timedelta(hours=2)


def hybrid(tmp_path: Path, driver: FakeBrowserDriver, transport: FakeTransport, *, chat: bool = False,
           writes: bool = True) -> XHybridAdapter:
    return XHybridAdapter(platform(driver, transport, allow_writes=writes, browser_chat=False),
                          adapter(tmp_path, transport, **(CHAT if chat else {})))


def credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", SECRET)


@pytest.mark.parametrize("pause,limit", [(0.25, None), (168, 1), (2.5, 100)])
def test_hybrid_factory_reuses_api_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                pause: float, limit: int | None) -> None:
    credentials(monkeypatch)
    api = settings(prices={"post_create": 0.123}, **CHAT)
    options = {**api, **SETTINGS, "pause_hours": pause, "max_operations_per_wake": limit}
    normalized = adapter_config("x", options)
    for key, value in adapter_config("x", api).items():
        assert normalized[key] == value
    transport = FakeTransport([])
    bot = build_adapter("x", normalized, tmp_path, transport)
    assert isinstance(bot, XHybridAdapter)
    assert bot.watch_minutes == bot.browser.watch_minutes == bot.api.watch_minutes == 10
    assert bot.streams == ("mentions", "dms") and bot.can_reconcile
    assert bot.browser.pause_hours == pause and bot.browser.browser.max_operations_per_wake == limit
    assert bot.api.prices["post_create"] == 0.123 and bot.api.auth.transport is transport is bot.browser.transport
    assert sum(tool.name == "x_dm_open" for tool in bot.public_tools()) == 1
    assert {tool.name for tool in bot.conversation_tools()} == {"x_dm_reply", "x_dm_read_more"}
    bot.data = {"test": "shared"}
    bot.owner_id = AUTHOR
    bot.dry_run = True
    bot.media_source = Mock()
    bot.media_checkpoint = Mock()
    for child in (bot.api, bot.browser):
        assert child.data is bot.data and child.owner_id == AUTHOR and child.dry_run
        assert child.media_source is bot.media_source and child.media_checkpoint is bot.media_checkpoint
    assert bot.execute(ToolCall("post", "x_post", ARGS["x_post"]), Scope("main")).data == {"dry_run": True}
    assert not transport.calls and not list(tmp_path.iterdir())


def test_hybrid_watch_settings_and_canonical_fingerprints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    credentials(monkeypatch)
    bot = build_adapter("x", {**FALLBACK, "watch_minutes": 0.5}, tmp_path, FakeTransport([]))
    assert isinstance(bot, XHybridAdapter)
    assert bot.watch_minutes == bot.browser.watch_minutes == bot.api.watch_minutes == 0.5
    bot.watch_minutes = 720
    assert bot.watch_minutes == bot.browser.watch_minutes == bot.api.watch_minutes == 720
    bot.browser.private_fingerprints = Mock(return_value={f"{ACCOUNT}-{AUTHOR}": "digest"})
    assert bot.private_fingerprints() == {f"{ACCOUNT}:{AUTHOR}": "digest"}


@pytest.mark.parametrize("overrides", [
    {"client_id_env": "invalid"}, {"client_secret_env": ""}, {"chat_keys_env": "EXAMPLE_CHAT"},
    {"chat_key_version_env": "EXAMPLE_VERSION"}, {"prices": {"bogus": 2}},
    {"poll": {"mention_page_size": 4}}, {"base_url": "invalid"}, {"authorize_url": "invalid"},
    {"redirect_uri": "invalid"}, {"target_stop_hours": 0},
    {"watch_minutes": 0}, {"watch_minutes": 721}, {"watch_minutes": True},
])
def test_hybrid_rejects_invalid_api_settings(overrides: Json) -> None:
    with pytest.raises(ConfigError):
        adapter_config("x", {**FALLBACK, **overrides})


@pytest.mark.parametrize("partial", [
    {"client_id_env": "EXAMPLE_ID"}, {"client_secret_env": "EXAMPLE_SECRET"}, {"prices": {}}, {"poll": {}}, CHAT,
])
def test_browser_api_settings_require_both_credentials(partial: Json) -> None:
    with pytest.raises(ConfigError):
        adapter_config("x", {**SETTINGS, **partial})


def test_browser_preferred_for_all_public_actions_at_zero_cost(tmp_path: Path, runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(tweet()), snapshot(timeline("HomeTimeline", tweet())),
                                snapshot(timeline("SearchTimeline", tweet())), CREATED_PAGE,
                                CREATED_PAGE, REPOST_PAGE, LIKE_PAGE, FOLLOW_PAGE])
    transport = FakeTransport([])
    bot = hybrid(tmp_path, driver, transport)
    assert bot.streams == ("mentions",)
    assert len(bot.public_tools()) == len({tool.name for tool in bot.public_tools()}) == 7
    run = runtime(adapter=bot, script=[reply("x_read_timeline", count=5), reply("x_search", query="example", count=10),
                                       *(reply(name, **args) for name, args in ARGS.items()), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert not transport.calls and len(driver.calls) == 8 and sum(step.commit for step in driver.executed) == 5
    assert not run.store.data["attempts"] and not run.store.data["platform_notices"]
    spent = run.store.data["platform_spend"]["2026-12"]["spent"]
    assert all(float(spent[tool]) == 0 for tool in ("x_poll", "x_read_timeline", "x_search", *ARGS))
    assert bot.browser.browser.operations_used == 8
    bot.start_wake()
    assert bot.browser.browser.operations_used == 0


@pytest.mark.parametrize("failure", [
    snapshot(capture("Other", {}, 429)), snapshot(title="Verify your identity"),
    snapshot(url="https://x.example.invalid/login"), snapshot(cookies={}),
    BrowserError("unavailable"), BrowserError("timeout"), BrowserError("unparsable"),
])
def test_precommit_fallback_same_call_persists_and_expires(
        tmp_path: Path, runtime: RuntimeFactory, failure: PageSnapshot | BrowserError,
        caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    driver = FakeBrowserDriver([mentions(tweet()), failure, CREATED_PAGE])
    transport = FakeTransport([response({"data": {"id": CREATED}}), response({"data": [post()]})])
    bot = hybrid(tmp_path, driver, transport)
    call = ToolCall("write", "x_post", ARGS["x_post"])
    assert bot.price(call) == 0
    run = runtime(adapter=bot, script=[reply(call.name, **call.arguments), reply("x_read_timeline", count=5),
                                       reply("x_like", target_id=POST), reply("x_follow", user_id=AUTHOR), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(driver.calls) == 2 and not driver.executed
    assert [item[0] for item in transport.calls] == ["POST", "GET"]
    assert transport.body(0) == call.arguments and "/timelines/" in transport.calls[1][1]
    assert not run.engine.backoff.platform_paused("x", NOW) and not run.store.data["attempts"]
    state = StateStore(run.data_dir).data["adapter_data"]["x"]
    assert state["browser_paused_until"] == UNTIL.isoformat()
    assert caplog.text.count("action=x_browser_failover_to_api") == 1
    spent = run.store.data["platform_spend"]["2026-12"]["spent"]
    assert float(spent["x_post"]) == 0.015 and float(spent["x_read_timeline"]) == 0.005
    assert bot.price(call) == bot.api.price(call) > 0
    for name in ("x_like", "x_follow"):
        unavailable = bot.execute(ToolCall("test", name, ARGS[name]), Scope("main"))
        assert unavailable.error and UNTIL.isoformat() in unavailable.data and name in unavailable.data
        assert unavailable.cost_usd == 0 and "fallback X API" in unavailable.data
        assert bot.reconcile(attempt(name), NOW).status == "unknown"
    assert len(transport.calls) == 2
    restarted = hybrid(tmp_path, driver, transport)
    restarted.data = state
    assert not restarted._browser_active(UNTIL - timedelta(microseconds=1))
    restarted.clock = lambda: UNTIL
    assert restarted.price(call) == 0 and restarted.execute(call, Scope("main")).data == {"id": CREATED}
    assert "browser_paused_until" not in state and len(transport.calls) == 2 and len(driver.calls) == 3


@pytest.mark.parametrize("name", ["x_like", "x_follow"])
@pytest.mark.parametrize("committed", [True, False])
def test_browser_exclusive_actions_never_retry_on_api(tmp_path: Path, name: str, committed: bool) -> None:
    driver = FakeBrowserDriver([BrowserError("timeout", committed=committed), snapshot(
        html=f'<button data-testid="unlike"></button><button data-testid="{AUTHOR}-unfollow"></button>')])
    transport = FakeTransport([])
    bot = hybrid(tmp_path, driver, transport)
    call = ToolCall("test", name, ARGS[name])
    if committed:
        with pytest.raises(BrowserError) as caught:
            bot.execute(call, Scope("main"))
        signal = bot.classify_error(caught.value)
        assert signal.kind == "none" and signal.outcome == "unknown"
    else:
        result = bot.execute(call, Scope("main"))
        assert result.error and "paused until" in result.data
    assert bot.data["browser_paused_until"] == UNTIL.isoformat()
    assert bot.reconcile(attempt(name), NOW).status == "unknown"
    assert bot.reconcile(attempt(name), UNTIL).status == "sent"
    assert not transport.calls and "browser_paused_until" not in bot.data


@pytest.mark.parametrize("failure", [
    BrowserError("timeout", committed=True), BrowserError("unavailable", committed=True),
    snapshot(capture("CreateTweet", {"data": {}})), snapshot(capture("CreateTweet", {
        "errors": [{"code": 88, "message": "Rate limit exceeded"}]})),
])
def test_ambiguous_send_uses_only_get_for_recovery(
        tmp_path: Path, runtime: RuntimeFactory, failure: BrowserError | PageSnapshot) -> None:
    driver = FakeBrowserDriver([mentions(), failure])
    transport = FakeTransport([response({"data": [post(CREATED, author_id=ACCOUNT, text="Example & test")]})])
    bot = hybrid(tmp_path, driver, transport)
    run = runtime(adapter=bot, script=[reply("x_post", **ARGS["x_post"])])
    run.engine.run(NOW)
    assert not transport.calls and sum(step.commit for step in driver.executed) == 1
    pending, = run.store.data["attempts"].values()
    assert pending["status"] == "pending_reconciliation" and not run.engine.backoff.platform_paused("x", NOW)
    assert StateStore(run.data_dir).data["adapter_data"]["x"]["browser_paused_until"] == UNTIL.isoformat()
    restart = runtime(adapter=hybrid(tmp_path, driver, transport), data_dir=run.data_dir)
    restart.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert not restart.store.data["attempts"] and len(driver.calls) == 2
    request, = transport.calls
    assert request[0] == "GET" and urlsplit(request[1]).path == f"/2/users/{ACCOUNT}/tweets"
    assert next(iter(restart.store.data["completed_actions"].values()))["result"] == CREATED
    assert float(restart.store.data["platform_spend"]["2026-12"]["spent"]["x_reconcile"]) == 0.005


def test_rejection_and_explicit_quota_do_not_switch(tmp_path: Path) -> None:
    driver = FakeBrowserDriver([snapshot(capture("CreateTweet", {
        "errors": [{"code": 187, "message": "Duplicate post"}]}))])
    transport = FakeTransport([])
    bot = hybrid(tmp_path, driver, transport)
    bot.browser.browser.max_operations_per_wake = 1
    for expected in ("rejected", "quota_exceeded"):
        with pytest.raises(BrowserError) as caught:
            bot.execute(ToolCall("test", "x_post", ARGS["x_post"]), Scope("main"))
        assert caught.value.kind == expected
        signal = bot.classify_error(caught.value)
        assert signal.kind == "none" and signal.outcome == "not_sent"
        assert "browser_paused_until" not in bot.data and not transport.calls
    api_error = XError(429, "Rate limited")
    assert bot.classify_error(api_error) == bot.api.classify_error(api_error)


def test_failed_web_reply_preserves_uploaded_media_checkpoint(
        tmp_path: Path, runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(tweet()), BrowserError("unavailable")])
    transport = FakeTransport([response({"data": {"id": "5000001"}}), response({"data": {"id": CREATED}})])
    bot = hybrid(tmp_path, driver, transport)
    run = runtime(adapter=bot, script=[reply("x_reply", target_id=POST, images=["example"]), ChatResult()])
    drawing = run.engine.drawings.add(PNG, "image/png", {"name": "example"})
    assert run.engine.run(NOW).main_completed
    assert not driver.executed and len(transport.calls) == 2
    assert transport.calls[0][1].endswith("/2/media/upload")
    assert transport.body(1) == {"reply": {"in_reply_to_tweet_id": POST}, "media": {"media_ids": ["5000001"]}}
    state = StateStore(run.data_dir).data
    assert state["adapter_data"]["x"]["media"][drawing["id"] + ":tweet_image"]["id"] == "5000001"
    assert float(state["platform_spend"]["2026-12"]["spent"]["x_reply"]) == pytest.approx(0.03)
    assert not state["attempts"]


def test_failed_search_falls_back_and_keeps_post_author_order(tmp_path: Path) -> None:
    driver = FakeBrowserDriver([snapshot(capture("SearchTimeline", {"errors": [{"code": 88}]}))])
    transport = FakeTransport([response({"data": [post(), post(CREATED), post("2000011", author_id="1000004")]}),
                               response({"data": {"retweeted": True}})])
    bot = hybrid(tmp_path, driver, transport)
    search = ToolCall("search", "x_search", {"count": 10, "query": "example"})
    result = bot.execute(search, Scope("main"))
    assert result.target_ids == (POST, AUTHOR, CREATED, "2000011", "1000004")
    assert result.author_ids == (AUTHOR, "1000004") and result.cost_usd == pytest.approx(0.015)
    assert bot.execute(ToolCall("repost", "x_repost", ARGS["x_repost"]), Scope("main")).data == {"reposted": True}
    assert len(driver.calls) == 1 and transport.body(1) == {"tweet_id": POST}


def test_api_mention_poll_and_cursor_on_failure(tmp_path: Path) -> None:
    driver = FakeBrowserDriver([BrowserError("unavailable"), mentions(tweet("2000007"))])
    transport = FakeTransport([response({"data": [post()]}), response({"data": [post("2000006")]})])
    bot = hybrid(tmp_path, driver, transport)
    data: Json = {}
    first = bot.poll({"data": data, "cursor": json.dumps({"mentions": "1", "dm": "2"})})
    assert first.events[0].event_id == POST and first.cost_usd == 0.005
    assert data is bot.api.data is bot.browser.data and data["browser_paused_until"] == UNTIL.isoformat()
    second = bot.poll({"cursor": first.cursor, "streams": ["mentions"]})
    assert json.loads(second.cursor) == {"mentions": "2000006", "dm": "2"}
    assert len(driver.calls) == 1 and all("/mentions?" in request[1] for request in transport.calls)
    bot.clock = lambda: UNTIL
    last = bot.poll({"cursor": second.cursor})
    assert json.loads(last.cursor) == {"mentions": "2000007", "dm": "2"}
    assert len(transport.calls) == 2 and "browser_paused_until" not in data


def test_fallback_for_unknown_profile_and_api_only_media(tmp_path: Path) -> None:
    driver = FakeBrowserDriver([snapshot(), snapshot(timeline("UserTweets"))])
    image = entry.check_image_png()
    lookup = response({"includes": {"media": [{"type": "photo", "media_key": "photo", "url": PHOTO}]}})
    transport = FakeTransport([response({"data": []}), HttpResponse(200, {}, image),
                               TransportError("temporary"), lookup, HttpResponse(200, {}, image),
                               lookup, HttpResponse(200, {}, image)])
    bot = hybrid(tmp_path, driver, transport)
    assert bot.reconcile(attempt("x_post"), NOW).status == "not_sent"
    assert bot.reconcile(attempt("x_reply"), NOW).status == "not_sent" and len(transport.calls) == 1
    source = {"kind": "x_post", "post_id": POST, "media_key": "photo"}
    assert bot.fetch_image({**source, "url": PHOTO}).cost_usd == 0
    assert bot.fetch_image({**source, "url": PHOTO}).cost_usd == bot.api.prices["image_lookup_post"]
    assert bot.fetch_image(source).cost_usd == bot.api.prices["image_lookup_post"]
    assert len(transport.calls) == 7 and not transport.responses


@pytest.mark.parametrize("cooling", [False, True])
def test_read_only_hybrid_cannot_write_even_via_api(tmp_path: Path, cooling: bool) -> None:
    driver = FakeBrowserDriver([])
    transport = FakeTransport([])
    bot = hybrid(tmp_path, driver, transport, chat=True, writes=False)
    if cooling:
        bot.data["browser_paused_until"] = UNTIL.isoformat()
    assert {tool.name for tool in bot.public_tools()} == {"x_read_timeline", "x_search", "x_dm_open"}
    assert not any(tool.writes for tool in bot.conversation_tools())
    for name, args in {**ARGS, "x_dm_reply": {"text": "example"}}.items():
        with pytest.raises(ValueError, match="disabled"):
            bot.execute(ToolCall("write", name, args), Scope("main"))
    assert not driver.calls and not transport.calls


def test_dm_poll_merge_private_routing_and_checkpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    driver = FakeBrowserDriver([mentions(tweet())])
    transport = FakeTransport([response({"data": []})])
    bot = hybrid(tmp_path, driver, transport, chat=True)
    monkeypatch.setattr(bot.api.chat, "ready", lambda: True)
    checkpoint = Mock()
    bot.media_checkpoint = checkpoint
    result = bot.poll({"cursor": json.dumps({"dm": "9", "mentions": "1"})})
    assert result.reached_cursor and len(result.events) == 1 and result.events[0].kind == "mention"
    assert json.loads(result.cursor) == {"dm": "9", "mentions": POST}
    assert len(transport.calls) == 1 and "/2/chat/conversations?" in transport.calls[0][1]
    assert bot.private_listing() == [] and bot.unclaimed_events() == ()
    assert checkpoint.called and "chat" in bot.data
    execute = Mock(return_value=ToolResult({"read": 1}, cost_usd=0.01))
    reconcile = Mock(return_value=ReconcileResult("sent", cost_usd=0.01))
    fetch = Mock(return_value=FetchedImage(b"fake", "image/png", "photo", None, 0, 1, 1))
    done = Mock()
    monkeypatch.setattr(bot.api, "execute", execute)
    monkeypatch.setattr(bot.api, "reconcile", reconcile)
    monkeypatch.setattr(bot.api, "fetch_image", fetch)
    monkeypatch.setattr(bot.api, "conversation_done", done)
    conversation = f"{ACCOUNT}:{AUTHOR}"
    scope = Scope("dm", "x", conversation, AUTHOR)
    monkeypatch.setattr(bot.api, "private_listing", lambda: [{"conversation": conversation}])
    fixed = {"recipient_id": AUTHOR, "conversation_id": conversation}
    for name, args in (("x_dm_open", {"conversation": conversation, "count": 1}),
                       ("x_dm_read_more", {**fixed, "count": 1}), ("x_dm_reply", {**fixed, "text": "example"})):
        current = Scope("main") if name == "x_dm_open" else scope
        call = ToolCall("test", name, args)
        assert bot.price(call) == bot.api.price(call)
        assert bot.execute(call, current, max_cost=1) == execute.return_value
        execute.assert_called_with(call, current, max_cost=1)
    assert bot.reconcile(attempt("x_dm_reply", text="example"), NOW) == reconcile.return_value
    assert bot.fetch_image({"kind": "x_chat"}, original=True) == fetch.return_value
    bot.conversation_done(scope)
    done.assert_called_once_with(scope)
    assert len(driver.calls) == 1


def test_merge_paid_private_progress_and_partial_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = hybrid(tmp_path, FakeBrowserDriver([mentions(tweet()), mentions(tweet())]), FakeTransport([]), chat=True)
    dm = event("9000001", kind="dm")
    cursor = json.dumps({"mentions": "1", "dm": "2"})
    partial = PollResult((dm,), None, {"dms": {"pending": True}}, False, 0.02)
    complete = PollResult((dm,), json.dumps({"mentions": "1", "dm": "3"}), {}, True, 0.01)
    poll = Mock(side_effect=[partial, complete, complete])
    monkeypatch.setattr(bot.api, "poll", poll)
    result = bot.poll({"cursor": cursor})
    assert not result.reached_cursor and result.progress == partial.progress and result.cost_usd == 0.02
    assert result.cursor == cursor and result.events[-1] == dm
    result = bot.poll({"cursor": cursor})
    assert result.reached_cursor and json.loads(result.cursor) == {"mentions": POST, "dm": "3"}
    assert result.cost_usd == 0.01 and len(result.events) == 2
    assert bot.poll({"streams": ["dms"]}) == complete
    assert all(call.args[0]["streams"] == ["dms"] for call in poll.call_args_list)


@pytest.mark.parametrize("browser_ok,api_id,tokens_present", [
    (True, ACCOUNT, True), (False, ACCOUNT, True), (True, AUTHOR, True), (True, ACCOUNT, False),
])
def test_cli_checks_both_accounts_and_bills_only_api(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], browser_ok: bool, api_id: str, tokens_present: bool) -> None:
    credentials(monkeypatch)
    selected = replace(config, adapters={"x": adapter_config("x", FALLBACK)})
    driver = FakeBrowserDriver([snapshot() if browser_ok else snapshot(title="Verify your identity")])
    transport = FakeTransport([response({"data": {"id": api_id}})])
    bot = hybrid(tmp_path if tokens_present else tmp_path / "other", driver, transport)
    factory = Mock(return_value=bot)
    monkeypatch.setattr(entry, "build_adapter", factory)
    code = entry.check_instance(selected, tmp_path, skip_model=True, skip_memory=True)
    assert code == (0 if browser_ok and api_id == ACCOUNT and tokens_present else 1)
    output = capsys.readouterr().out
    assert "X (browser):" in output and len(driver.calls) == 1 and SECRET not in output
    factory.assert_called_once()
    maintenance = tmp_path / "maintenance.jsonl"
    if tokens_present:
        assert len(transport.calls) == 1 and urlsplit(transport.calls[0][1]).path == "/2/users/me"
        assert ("X: account matches" if api_id == ACCOUNT else "X: account does not match") in output
        record = json.loads(maintenance.read_text(encoding="utf-8"))
        assert record["category"] == "check_x" and record["usd"] == bot.api.prices["user_read"]
    else:
        assert "run x-auth first" in output and not transport.calls and not maintenance.exists()


def test_cli_hybrid_requires_credentials_and_allows_oauth_and_chat(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    selected = replace(config, adapters={"x": adapter_config("x", {**FALLBACK, **CHAT})})
    for key in ("EXAMPLE_X_CLIENT_ID", "EXAMPLE_X_CLIENT_SECRET", *CHAT.values()):
        monkeypatch.delenv(key, raising=False)
    assert entry.check_instance(selected, tmp_path, skip_model=True, skip_memory=True) == 2
    assert entry.x_auth_command(selected, tmp_path, "init", None) == 2
    credentials(monkeypatch)
    assert entry.required_secrets(selected, model=False, memory=False, adapters=True) == sorted(CHAT.values())
    assert entry.x_auth_command(selected, tmp_path, "status", None) == 0
    assert entry.x_auth_command(selected, tmp_path, "init", None) == 0
    assert (tmp_path / "x_pending_auth.json").is_file()
    monkeypatch.setattr(entry.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    request = Mock(return_value={"data": []})
    monkeypatch.setattr(entry.XClient, "request", request)
    assert entry.x_chat_command(selected, tmp_path, tmp_path / "example.env") == 1
    request.assert_called_once_with("GET", f"/2/users/{ACCOUNT}/public_keys")
    output = capsys.readouterr().out
    assert "X: no token file" in output and "X Chat is not set up" in output and SECRET not in output
    request.return_value = {"data": [{"public_key_version": "1", "juicebox_config": {}}]}
    monkeypatch.setattr(entry.getpass, "getpass", lambda prompt: "fictional")
    keys = bytearray(b"sample")
    monkeypatch.setattr(entry, "unlock_keys", lambda *args: keys)
    path = tmp_path / "example.env"
    assert entry.x_chat_command(selected, tmp_path, path) == 0
    assert "VESSEL_X_CHAT_KEY_VERSION=1" in path.read_text(encoding="utf-8") and not any(keys)
