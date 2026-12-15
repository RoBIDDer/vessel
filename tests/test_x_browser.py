"""Browser mode, entirely offline, including the CDP wire protocol."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
import logging
from pathlib import Path
import struct
import tomllib
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError
from urllib.parse import parse_qs, quote, quote_plus, unquote, urlsplit

import pytest

import vessel.__main__ as entry
from tests.conftest import NOW, ROOT, RuntimeFactory
from tests.fakes import FakeAdapter
from tests.fakes.browser import (
    ACCOUNT, AUTHOR, COOKIES, IMAGE, PHOTO, SETTINGS, FakeBrowserDriver, FakeCdpSocket, capture,
    event, item, mentions, platform, server_frame, snapshot, timeline, tweet,
)
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport
from tests.fakes.x import settings as api_settings
from tests.test_sessions import reply
from vessel import __version__
from vessel.adapters import build_adapter
from vessel.adapters.x import XAdapter, browser_selectors as selectors
from vessel.adapters.x.browser_adapter import XBrowserAdapter
from vessel.adapters.x.browser_parse import extract_account_id, parse_tweets
from vessel.browser import CdpDriver, cdp_driver
from vessel.browser.cdp_driver import MAX_BODY
from vessel.browser.session import PacedBrowser, check_block, redact_secrets
from vessel.browser.types import BrowserError, BrowserFile, BrowserStep, CapturedResponse, PageSnapshot
from vessel.config import ConfigError, InstanceConfig, adapter_config, cdp_endpoint
from vessel.core.prompt import quoted
from vessel.http import HttpResponse, TransportError
from vessel.types import BackoffSignal, ChatResult, InboundEvent, Json, PollResult, ReconcileResult, Scope, ToolCall


def outputs(run: SimpleNamespace) -> list[Json]:
    return [json.loads(item["content"]) for item in run.provider.calls[-1][0] if item["role"] == "tool"]


def test_api_default_and_explicit_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_X_CLIENT_ID", "fictional-client")
    monkeypatch.setenv("EXAMPLE_X_CLIENT_SECRET", "fictional-secret")
    default = adapter_config("x", api_settings())
    explicit = adapter_config("x", api_settings(mode="api"))
    assert explicit == {**default, "mode": "api"}
    for settings in (default, explicit):
        assert isinstance(build_adapter("x", settings, tmp_path, FakeTransport([])), XAdapter)
    for mode in ("api", "other", None, 1):
        with pytest.raises(ConfigError):
            adapter_config("x", {**SETTINGS, "mode": mode})
    with pytest.raises(ConfigError):
        adapter_config("x", api_settings(mode="invalid"))
    with pytest.raises(ConfigError):
        adapter_config("x", api_settings(mode="api", cdp_url=SETTINGS["cdp_url"]))


def test_browser_settings_and_factory_without_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert adapter_config("x", SETTINGS) == {
        **SETTINGS, "max_operations_per_wake": None, "min_interval_seconds": 3.0, "pause_hours": 2.0,
        "allow_writes": True, "browser_chat": True, "watch_minutes": 10.0,
        "timeout_seconds": 30.0, "enabled": True,
    }
    custom = {**SETTINGS, "enabled": False, "allow_writes": False, "browser_chat": False,
              "timeout_seconds": 0.25, "pause_hours": 1.5, "watch_minutes": 0.5,
              "max_operations_per_wake": 100, "min_interval_seconds": 60}
    assert adapter_config("x", custom) == custom
    with pytest.raises(ConfigError, match="X adapter name must be x"):
        adapter_config("other", SETTINGS)
    for key in SETTINGS:
        with pytest.raises(ConfigError):
            adapter_config("x", {name: value for name, value in SETTINGS.items() if name != key})
    monkeypatch.setattr("vessel.adapters.resolve_secret", lambda *args: pytest.fail("Unexpected credential access"))
    transport = FakeTransport([])
    bot = build_adapter("x", {**custom, "cdp_url": SETTINGS["cdp_url"] + "/"}, tmp_path, transport)
    assert isinstance(bot, XBrowserAdapter) and bot.transport is transport
    assert isinstance(bot.browser.driver, CdpDriver) and bot.browser.driver.cdp_url == SETTINGS["cdp_url"]
    assert bot.browser.max_operations_per_wake == 100 and bot.browser.min_interval_seconds == 60
    assert bot.pause_hours == 1.5 and bot.browser.timeout_seconds == 0.25
    assert bot.watch_minutes == 0.5 and bot.private_fingerprints() == {}
    assert not bot.data and not transport.calls and not list(tmp_path.iterdir())


@pytest.mark.parametrize("url", [
    "http://localhost:9222", "http://127.0.0.1:9222", "http://[::1]:9222", "http://host.docker.internal:9222",
    "http://browser:9222", "https://cdp.example.invalid", "ws://browser:9222", "wss://cdp.example.invalid/session",
    "ws://local-browser:9222/devtools/browser/example",
])
def test_cdp_endpoints(url: str) -> None:
    assert adapter_config("x", {**SETTINGS, "cdp_url": url + "/"})["cdp_url"] == url


@pytest.mark.parametrize("url", [
    "", None, True, "  ", "browser", "http://", "ws://:9222", "http://other.invalid:9222",
    "ws://192.0.2.1:9222", "https://user:fictional@cdp.example.invalid", "http://@localhost",
    "http://browser?q=fictional", "wss://browser#fictional", "http://localhost?", "https://x.invalid#",
    "ftp://localhost", "http://bad_name", "http://-browser", "http://browser:0", "https://browser:abc",
    "https://browser:65536", "http://[::1", "https://[::1]bad", "http://a\nb", "https://bad name",
    "https://cdp..invalid", "https://bad_name.invalid", "http://" + "b" * 64,
])
def test_cdp_rejects_unsafe_and_malformed_endpoints(url: object) -> None:
    with pytest.raises(ConfigError) as failure:
        cdp_endpoint(url, "cdp_url")
    assert "fictional" not in str(failure.value)


@pytest.mark.parametrize("change", [
    {key: value} for key, invalid in {
        "max_operations_per_wake": (0, 101, 1.5, True, "2"), "min_interval_seconds": (0.9, 60.1, True, "1"),
        "pause_hours": (0, 0.1, 169, False, float("nan")), "timeout_seconds": (-1, 0, False, float("inf")),
        "allow_writes": (None, 1, 0, "true"),
        "watch_minutes": (None, True, "1", 0, -1, 720.1, float("nan"), float("inf")),
        "account_id": (1000002, True, "", "1x", " 123", "\u0661"), "enabled": (1, None),
    }.items() for value in invalid
] + [{key: "EXAMPLE_SETTING"} for key in (
    "client_id_env", "client_secret_env", "chat_keys_env", "chat_key_version_env", "prices", "poll", "redirect_uri",
    "base_url", "authorize_url", "target_stop_hours", "extra",
)])
def test_invalid_browser_settings(change: Json) -> None:
    with pytest.raises(ConfigError):
        adapter_config("x", {**SETTINGS, **change})


def test_version_and_stdlib_browser_dependencies() -> None:
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert metadata["version"] == __version__ == "0.21.0"
    assert all("playwright" not in name.lower() for name in metadata["dependencies"])
    assert "browser" not in metadata.get("optional-dependencies", {})


@pytest.fixture
def cdp(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    sock = FakeCdpSocket()
    version = {"webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/browser/example?test=1"}
    discovery = Mock(return_value=BytesIO(json.dumps(version).encode()))
    connect = Mock(return_value=sock)
    tls = Mock()
    tls.wrap_socket.return_value = sock
    monkeypatch.setattr("urllib.request.OpenerDirector.open", discovery)
    monkeypatch.setattr(cdp_driver, "socket", SimpleNamespace(create_connection=connect))
    monkeypatch.setattr(cdp_driver, "ssl", SimpleNamespace(create_default_context=lambda: tls))
    monkeypatch.setattr(cdp_driver, "time", SimpleNamespace(monotonic=sock.clock.now, sleep=sock.clock.sleep))
    return SimpleNamespace(sock=sock, discovery=discovery, connect=connect, tls=tls,
                           driver=CdpDriver(SETTINGS["cdp_url"]))


def assert_temporary_closed(sock: FakeCdpSocket) -> None:
    assert sock.closed
    assert sock.methods.count("Target.closeTarget") == 1 and sock.methods[-1] == "Target.closeTarget"
    assert sock.calls[-1]["params"] == {"targetId": "temporary"}
    assert "sessionId" not in sock.calls[-1] and "Browser.close" not in sock.methods


@pytest.mark.parametrize("endpoint,host,port,header", [
    ("http://host.docker.internal:9222", "host.docker.internal", 9222, "127.0.0.1:9222"),
    ("http://browser:9222", "browser", 9222, "127.0.0.1:9222"),
    ("http://localhost:9222", "localhost", 9222, "localhost:9222"),
    ("http://[::1]:9222", "::1", 9222, "[::1]:9222"),
    ("https://cdp.example.invalid/prefix", "cdp.example.invalid", 443, "127.0.0.1:443"),
])
def test_cdp_discovery_rewrites_advertised_address(
        cdp: SimpleNamespace, endpoint: str, host: str, port: int, header: str) -> None:
    CdpDriver(endpoint).open_page(selectors.HOME_URL, timeout_seconds=1.25)
    request, = cdp.discovery.call_args.args
    assert request.full_url == endpoint + "/json/version" and request.get_header("Host") == header
    assert cdp.discovery.call_args.kwargs["timeout"] == 1.25
    cdp.connect.assert_called_once_with((host, port), timeout=1.25)
    assert cdp.sock.handshake.startswith("GET /devtools/browser/example?test=1 HTTP/1.1\r\n")
    assert f"\r\nHost: {header}\r\n" in cdp.sock.handshake
    if endpoint.startswith("https:"):
        cdp.tls.wrap_socket.assert_called_once_with(cdp.sock, server_hostname=host)
    else:
        cdp.tls.wrap_socket.assert_not_called()
    assert_temporary_closed(cdp.sock)


@pytest.mark.parametrize("scheme", ["ws", "wss"])
def test_cdp_direct_socket_masked_frames_fragments_and_ping(cdp: SimpleNamespace, scheme: str) -> None:
    sock = cdp.sock
    sock.handshake_tail = server_frame(b"early", 9)
    sock.fragment_eval = True
    # Force the 64-bit length encoding in each direction, alongside shorter command frames.
    url = selectors.SEARCH_URL + "?q=" + "a" * 65536
    sock.response("data", "b" * 65536)
    page = CdpDriver(f"{scheme}://browser:9222/devtools/browser/direct").open_page(url)
    cdp.discovery.assert_not_called()
    cdp.connect.assert_called_once_with(("browser", 9222), timeout=30.0)
    assert cdp.tls.wrap_socket.called == (scheme == "wss")
    assert sock.handshake.startswith("GET /devtools/browser/direct HTTP/1.1\r\nHost: 127.0.0.1:9222\r\n")
    assert sock.controls == [(10, b"early"), (10, b"ping"), (8, b"")]
    assert sock.calls[4]["params"] == {"url": url} and page.title == "Home"
    assert page.responses[0].body == b"b" * 65536
    assert_temporary_closed(sock)


def test_cdp_commands_session_and_late_completion(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.page["url"] = "https://x.example.invalid/final"
    data = "example \u2603".encode()
    request_id = sock.response("SearchTimeline", base64.b64encode(data).decode(), encoded=True, mime="text/plain")
    # The response arrives before the navigate reply. Only our session's completion counts.
    sock.before_reply["Page.navigate"] = [
        {**event("Network.responseReceived", response={"url": "other", "status": 429}), "sessionId": "other"},
        sock.after_navigation.pop(0), event("Page.domContentEventFired"),
    ]
    sock.response("irrelevant")
    page = cdp.driver.open_page(selectors.SEARCH_URL, wait_patterns=("SearchTimeline",),
                                capture_patterns=("SearchTimeline",), timeout_seconds=2)
    cdp.driver.close()
    assert sock.methods == [
        "Target.createTarget", "Target.attachToTarget", "Network.enable", "Page.enable", "Page.navigate",
        "Runtime.evaluate", "Network.getCookies", "Network.getResponseBody", "Target.closeTarget",
    ]
    assert all("sessionId" not in call for call in sock.calls[:2])
    assert all(call["sessionId"] == "our-session" for call in sock.calls[2:-1])
    assert sock.calls[0]["params"] == {"url": "about:blank"}
    assert sock.calls[1]["params"] == {"targetId": "temporary", "flatten": True}
    assert sock.calls[4]["params"] == {"url": selectors.SEARCH_URL}
    assert sock.calls[5]["params"]["returnByValue"] is True
    assert sock.calls[6]["params"] == {"urls": [sock.page["url"]]}
    assert sock.calls[7]["params"] == {"requestId": request_id}
    assert page.url == sock.page["url"] and page.cookies == COOKIES and page.title == "Home"
    assert page.text == "a" * 8000 and page.html_excerpt == "b" * 16000
    assert page.responses == (CapturedResponse("SearchTimeline", 200, "text/plain", data),)
    assert sock.clock.now() < 0.1
    assert_temporary_closed(sock)


@pytest.mark.parametrize("kind,operation", [
    ("timeline", "HomeTimeline"), ("timeline", "HomeLatestTimeline"), ("search", "SearchTimeline"),
    ("mentions", "NotificationsTimeline"), ("check", "Viewer"), ("check", "HomeTimeline"),
])
def test_x_capture_waits_for_graphql_completion_and_ignores_static_bundle(kind: str, operation: str) -> None:
    bundle = f"https://static.example.invalid/shared~bundle.{operation}.js"
    wait = selectors.WAIT_PATTERNS[kind]
    patterns = selectors.CAPTURE_PATTERNS[kind]
    assert not any(pattern in bundle for pattern in wait)
    assert all(pattern.startswith("/i/api/") for pattern in patterns)

    recorder = cdp_driver._Capture(wait, patterns)
    recorder.event("Network.responseReceived", {
        "requestId": "script", "response": {"url": bundle, "status": 200, "mimeType": "application/javascript"},
    })
    recorder.event("Network.loadingFinished", {"requestId": "script"})
    assert not recorder.pending and not recorder.ready

    url = f"https://x.example.invalid/i/api/graphql/example/{operation}"
    recorder.event("Network.responseReceived", {
        "requestId": "data", "response": {"url": url, "status": 200, "mimeType": "application/json"},
    })
    assert not recorder.ready
    recorder.event("Network.loadingFinished", {"requestId": "data"})
    assert recorder.ready and recorder.pending["data"].url == url


@pytest.mark.parametrize("load_event", ["Page.loadEventFired", "Page.domContentEventFired"])
def test_cdp_capture_includes_both_limits_and_skips_extra_bodies(cdp: SimpleNamespace, load_event: str) -> None:
    sock = cdp.sock
    sock.load_event = load_event
    sock.response("not-json", mime="text/plain")
    sock.response("oversized", length=MAX_BODY + 1)
    body = "x" * (5 * 1024 * 1024)
    first = sock.response("data/0", body, length=len(body), mime="Application/JSON; charset=utf-8")
    for i in range(1, 32):
        sock.response(f"data/{i}")
    page = cdp.driver.open_page(selectors.HOME_URL)
    assert len(page.responses) == 30 and page.responses[0].body == body.encode()
    assert page.responses[-1].url == "data/29"
    ids = [call["params"]["requestId"] for call in sock.calls if call["method"] == "Network.getResponseBody"]
    assert ids == [str(i) for i in range(int(first), int(first) + 30)]
    assert not sock.clock.sleeps
    assert_temporary_closed(sock)


def test_cdp_skip_failed_unfinished_and_oversized_bodies(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.response("cancelled", None)
    sock.response("bad-base64", "!!!", encoded=True)
    sock.response("large", "x" * (MAX_BODY + 1))
    sock.response("large-encoded", base64.b64encode(b"x" * (MAX_BODY + 1)).decode(), encoded=True)
    unfinished = sock.response("still-loading", finished=False)
    sock.response("good", "ok")
    page = cdp.driver.open_page(selectors.HOME_URL)
    assert page.responses == (CapturedResponse("good", 200, "application/json", b"ok"),)
    assert all(call["params"].get("requestId") != unfinished for call in sock.calls)
    assert_temporary_closed(sock)


def test_cdp_invalid_wire_message_during_body_read_is_fatal(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.response("data")
    sock.before_reply["Network.getResponseBody"] = [server_frame(b"private-invalid-json")]
    with pytest.raises(BrowserError) as failure:
        cdp.driver.open_page(selectors.HOME_URL)
    assert failure.value.kind == "unavailable" and "private" not in str(failure.value)
    assert_temporary_closed(sock)


@pytest.mark.parametrize("wait", [(), ("SearchTimeline",)])
def test_cdp_event_timeout_preserves_login_snapshot(cdp: SimpleNamespace, wait: tuple[str, ...]) -> None:
    sock = cdp.sock
    sock.page["url"] = "https://x.example.invalid/i/flow/login"
    sock.load_event = "Page.loadEventFired" if wait else None
    request_id = sock.response("SearchTimeline", finished=False)
    sock.after_navigation.append({**event("Network.loadingFinished", requestId=request_id), "sessionId": "other"})
    with pytest.raises(BrowserError) as failure:
        PacedBrowser(cdp.driver, timeout_seconds=2).open_page(
            selectors.SEARCH_URL, login_paths=selectors.LOGIN_PATHS, wait_patterns=wait)
    assert failure.value.kind == "auth"
    assert 1 < sock.clock.now() < 2
    assert sock.methods[-3:] == ["Runtime.evaluate", "Network.getCookies", "Target.closeTarget"]
    assert_temporary_closed(sock)


@pytest.mark.parametrize("error,status,kind", [
    ("net::ERR_HTTP_RESPONSE_CODE_FAILURE", 403, "challenge"),
    ("net::ERR_HTTP_RESPONSE_CODE_FAILURE", 429, "rate_limited"),
    ("net::ERR_NAME_NOT_RESOLVED", None, "unavailable"),
    ("net::ERR_CONNECTION_REFUSED", None, "unavailable"),
])
def test_cdp_navigation_http_errors_reach_block_detection(
        cdp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, error: str, status: int | None, kind: str) -> None:
    sock = cdp.sock
    original = sock._result

    def result(command: Json) -> Json | None:
        if command["method"] == "Page.navigate":
            return {"errorText": error}
        return original(command)

    monkeypatch.setattr(sock, "_result", result)
    if status is not None:
        # Deliver the HTTP response after the navigation reply.
        sock.response(selectors.HOME_URL, status=status, mime="text/html")
    if status == 403:
        sock.page["title"] = "Verify your identity"
    with pytest.raises(BrowserError) as failure:
        PacedBrowser(cdp.driver, timeout_seconds=2).open_page(
            selectors.HOME_URL, wait_patterns=selectors.WAIT_PATTERNS["timeline"],
            capture_patterns=selectors.CAPTURE_PATTERNS["timeline"], challenge_markers=selectors.CHALLENGE_MARKERS)
    assert failure.value.kind == kind
    assert ("Runtime.evaluate" in sock.methods) == (status == 403)
    assert_temporary_closed(sock)


@pytest.mark.parametrize("stage", ["Page.navigate", "after-cap", "Network.getResponseBody"])
def test_cdp_rate_limit_overrides_filters_limits_and_pending_commands(cdp: SimpleNamespace, stage: str) -> None:
    sock = cdp.sock
    for _ in range(35):
        sock.response("Viewer")
    limited = event("Network.responseReceived", requestId="stop", response={"url": "other", "status": 429})
    if stage == "after-cap":
        sock.after_navigation.append(limited)
    else:
        sock.before_reply[stage] = [limited]
    with pytest.raises(BrowserError) as failure:
        PacedBrowser(cdp.driver).open_page(selectors.HOME_URL, capture_patterns=("Viewer",))
    assert failure.value.kind == "rate_limited" and failure.value.status == 429
    if stage == "Network.getResponseBody":
        assert sock.methods.count("Network.getResponseBody") == 1
    else:
        assert "Runtime.evaluate" not in sock.methods
    assert_temporary_closed(sock)


@pytest.mark.parametrize("stage,kind", [
    ("discovery", "timeout"), ("connection", "unavailable"), ("upgrade", "unavailable"),
    ("accept", "unavailable"), ("frame", "unavailable"), ("close", "unavailable"),
])
def test_cdp_connection_and_protocol_failures_are_safe(cdp: SimpleNamespace, stage: str, kind: str) -> None:
    sock = cdp.sock
    if stage == "discovery":
        cdp.discovery.side_effect = URLError(TimeoutError("private-timeout"))
    elif stage == "connection":
        cdp.connect.side_effect = ConnectionRefusedError("private-endpoint")
    elif stage == "upgrade":
        sock.status = "500 private-response"
    elif stage == "accept":
        sock.bad_accept = True
    elif stage == "frame":
        sock.handshake_tail = b"\x81\x7f" + struct.pack(">Q", 1 << 40)
    else:
        sock.handshake_tail = server_frame(b"\x03\xe8private-close", 8)
    with pytest.raises(BrowserError) as failure:
        cdp.driver.open_page("https://x.example.invalid/?q=private-query")
    assert failure.value.kind == kind and "private" not in repr(failure.value)
    assert not failure.value.url
    assert sock.closed == (stage not in ("discovery", "connection"))
    assert "Target.closeTarget" not in sock.methods
    if stage == "close":
        assert sock.controls == [(8, b"\x03\xe8private-close")]


@pytest.mark.parametrize("stage,kind", [
    ("Target.attachToTarget", "unavailable"), ("Network.enable", "unavailable"),
    ("Page.navigate", "timeout"), ("Runtime.evaluate", "unavailable"), ("Network.getCookies", "timeout"),
])
def test_cdp_command_failures_always_release_target(cdp: SimpleNamespace, stage: str, kind: str) -> None:
    sock = cdp.sock
    if kind == "timeout":
        sock.no_reply = stage
    else:
        sock.fail = stage
    with pytest.raises(BrowserError) as failure:
        cdp.driver.open_page("https://x.example.invalid/?q=private-query", timeout_seconds=1)
    assert failure.value.kind == kind and "private" not in str(failure.value)
    assert sock.methods[-2] == stage
    assert sock.clock.now() <= 1
    assert_temporary_closed(sock)


@pytest.mark.parametrize("operation,kind", [
    ("HomeTimeline", "timeline"), ("HomeLatestTimeline", "timeline"), ("SearchTimeline", "search"),
    ("NotificationsTimeline", "mentions"), ("Notifications", "mentions"),
])
def test_graphql_tweets_modules_quotes_media_and_deduplication(operation: str, kind: str) -> None:
    media = [IMAGE, {**IMAGE, "type": "video", "media_key": "video-key"},
             {"id": 3000003, "type": "animated_gif", "media_url_https": PHOTO, "sizes": {"large": {"w": 22, "h": 33}}},
             {**IMAGE, "media_url_https": "https://pbs.twimg.com.example.invalid/image"},
             {**IMAGE, "type": "other"}, None]
    post = tweet(created_at="Fri Dec 04 14:00:00 +0800 2026", conversation_id_str="1234",
                 in_reply_to_status_id_str="2345", extended_entities={"media": media})
    post["note_tweet"] = {"note_tweet_results": {"result": {"text": "Long &amp; complete\x00\x7f\npost"}}}
    original = tweet("123", author="456", full_text="Original &lt;post&gt;", entities={"media": [IMAGE]})
    post["quoted_status_result"] = {"result": {"__typename": "TweetWithVisibilityResults", "tweet": original}}
    wrapper = {"__typename": "TweetWithVisibilityResults", "tweet": post}
    repost = tweet("2000002", retweeted_status_result={"result": tweet("12345")})
    fallback = tweet("2000003", user_id_str="555", created_at="2026-12-04T06:00:00Z")
    del fallback["core"]
    entries = [{"content": item(wrapper)}, {"content": {"items": [{"item": item(repost)}]}},
               {"content": {"cursorType": "Bottom"}}, {"content": item(tweet("abc"))},
               {"content": item(tweet("444", author="bad"))}, {"content": item(tweet("333", created_at="bad"))}]
    instructions = [{"type": "TimelineAddEntries", "entries": entries},
                    {"type": "TimelineAddToModule", "moduleItems": [{"item": item(fallback)}, None]}]
    response = capture(operation, {"data": {"timeline": {"timeline": {"instructions": instructions}}}})
    other = "SearchTimeline" if kind == "timeline" else "HomeTimeline"
    page = snapshot(timeline(other, tweet("777")), response, timeline(operation, tweet(full_text="duplicate")))
    result = parse_tweets(page, kind=kind)
    assert [post["id"] for post in result] == (["2000001", "2000002", "2000003"] if kind == "mentions"
                                              else ["2000001", "2000003"])
    first = result[0]
    assert first["text"] == "Long & complete\npost" and first["created_at"] == NOW.isoformat()
    assert first["author_id"] == AUTHOR and first["conversation_id"] == "1234"
    assert first["in_reply_to_status_id"] == "2345"
    assert [source["media_type"] for source in first["media"]] == ["photo", "video", "animated_gif"]
    assert first["media"][0] == {"kind": "x_post", "post_id": "2000001", "media_key": "3000001",
                                 "url": PHOTO, "media_type": "photo", "width": 12, "height": 34}
    assert first["media"][1]["media_key"] == "video-key"
    assert first["media"][2]["media_key"] == "3000003" and first["media"][2]["height"] == 33
    assert first["context"] == [{"relation": "quoted", "id": "123", "author_id": "456", "text": "Original <post>",
                                 "media": [{**first["media"][0], "post_id": "123"}]}]
    assert result[-1] == {"id": "2000003", "author_id": "555", "text": "Example & test", "media": [],
                          "context": [], "created_at": NOW.isoformat(), "conversation_id": "2000003",
                          "in_reply_to_status_id": None}


@pytest.mark.parametrize("ordered", [True, False])
def test_web_v2_mentions_and_quote_resolution(ordered: bool) -> None:
    base = {"user_id_str": AUTHOR, "created_at": NOW.isoformat(), "full_text": "public &amp; quoted"}
    posts = {"10": {**base, "id_str": "10", "quoted_status_id_str": "8", "conversation_id_str": "6",
                    "in_reply_to_status_id_str": "7", "extended_entities": {"media": [IMAGE]}},
             "8": {**base, "id_str": "8", "user_id_str": "777", "full_text": "quoted original"},
             "9": {**base, "id_str": "9"}, "11": {**base, "id_str": "bad"}}
    payload: Json = {"globalObjects": {"tweets": posts}}
    if ordered:
        entries = [{"entryId": "tweet-9"}, {"content": {"item": {"content": {"tweet": {"id": "10"}}}}}]
        payload["timeline"] = {"instructions": [{"addEntries": {"entries": entries}}]}
    page = snapshot(capture("/i/api/2/notifications/mentions.json", payload))
    result = parse_tweets(page, kind="mentions")
    assert [post["id"] for post in result] == (["9", "10"] if ordered else ["10", "8", "9"])
    post = next(post for post in result if post["id"] == "10")
    assert post["conversation_id"] == "6" and post["in_reply_to_status_id"] == "7"
    assert post["media"][0]["url"] == PHOTO and post["text"] == "public & quoted"
    assert post["context"] == [{"relation": "quoted", "id": "8", "author_id": "777",
                                "text": "quoted original", "media": []}]


def viewer(identity: object) -> CapturedResponse:
    return capture("Viewer", {"data": {"viewer": {"user_results": {"result": {"rest_id": identity}}}}})


def test_identity_precedence_and_strict_numeric_ids() -> None:
    assert extract_account_id(snapshot(viewer(AUTHOR))) == AUTHOR
    credentials = capture("/i/api/1.1/account/verify_credentials.json", {"id_str": "555"})
    assert extract_account_id(snapshot(viewer("wrong"), credentials)) == "555"
    assert extract_account_id(snapshot(viewer(123), cookies={})) is None
    assert extract_account_id(snapshot(capture("Viewer", {}, 401), cookies={})) is None
    for value in ("u=123", "u%3D123", '"u%3d123"', "%22u%3D123%22"):
        assert extract_account_id(snapshot(cookies={"twid": value})) == "123"
    for value in ("", "u=abc", "u=123x", "123", "du=123"):
        assert extract_account_id(snapshot(cookies={"twid": value})) is None


def test_identity_required_for_check_but_missing_evidence_does_not_discard_valid_mentions() -> None:
    page = snapshot(timeline("NotificationsTimeline", tweet()), cookies={})
    driver = FakeBrowserDriver([page, page])
    bot = platform(driver)
    assert bot.check() == (False, "X (browser): not logged in or account identity could not be read")
    assert bot.poll({"streams": ["mentions"]}).events[0].author_id == AUTHOR
    assert bot.browser.operations_used == 1


def test_empty_timeline_distinct_from_no_matching_response() -> None:
    page = snapshot(viewer(ACCOUNT), timeline("SearchTimeline", tweet()), capture("HomeTimeline", {}, 403),
                    capture("HomeLatestTimeline", {}, 503), CapturedResponse("HomeTimeline", 200, "text/html", b"bad"))
    with pytest.raises(BrowserError) as failure:
        parse_tweets(page, kind="timeline")
    assert failure.value.kind == "unparsable" and failure.value.says == "No X data response was captured"
    assert parse_tweets(snapshot(timeline("HomeTimeline")), kind="timeline") == []
    with pytest.raises(BrowserError, match="No X data response"):
        parse_tweets(snapshot(capture("NotificationsSettings", {}), capture("Other?q=NotificationsTimeline", {})),
                     kind="mentions")
    assert parse_tweets(snapshot(timeline("Notifications?variables=example", tweet())), kind="mentions")[0]["id"] == "2000001"


def test_poll_filters_numeric_cursor_self_and_other_streams_preserving_state() -> None:
    post = tweet("10", conversation_id_str="5", in_reply_to_status_id_str="6")
    post["quoted_status_result"] = {"result": tweet("7")}
    quote_only = tweet("11")
    quote_only["quoted_status_result"] = {"result": tweet("8")}
    page = mentions(post, tweet("9"), tweet("8"), tweet("15", author=ACCOUNT), quote_only, post)
    driver = FakeBrowserDriver([page, page, mentions()])
    bot = platform(driver, browser_chat=False)
    assert bot.poll({"streams": ["dms"]}) == bot.poll({"streams": []}) == PollResult(cost_usd=0.0)
    assert not driver.calls
    state = {"streams": ["mentions"], "cursor": json.dumps({"mentions": "9", "dm": "1"})}
    result = bot.poll(state)
    assert result.reached_cursor and result.cost_usd == 0 and result.progress == {}
    assert json.loads(result.cursor) == {"mentions": "15", "dm": "1"}
    assert [event.event_id for event in result.events] == ["10", "11"]
    context = [{"relation": "quoted", "id": "7", "author_id": AUTHOR, "text": "Example & test", "media": []}]
    assert result.events[0] == InboundEvent("x", "10", "mention", "5", AUTHOR, "Example & test", NOW, "6",
        {"id": "10", "text": "Example & test", "author_id": AUTHOR, "context": context, "media": []})
    assert result.events[1].ref_id == "8"
    for _ in range(2):
        repeated = bot.poll({"cursor": result.cursor})
        assert repeated.cursor == result.cursor and not repeated.events
    assert all(call["url"] == selectors.MENTIONS_URL for call in driver.calls)


def test_heartbeat_archives_mention_before_prompt_and_never_advertises_writes_or_dms(runtime: RuntimeFactory) -> None:
    post = tweet(full_text="One incoming mention")
    post["quoted_status_result"] = {"result": tweet("42", full_text="Quoted text")}
    page = mentions(post, tweet("2000002", author=ACCOUNT, full_text="self post"))
    driver = FakeBrowserDriver([page, page])
    bot = platform(driver, allow_writes=False, browser_chat=False)
    assert (bot.name, bot.label, bot.streams) == ("x", "X", ("mentions",))
    assert not bot.can_reconcile and bot.reconcile({}, NOW) == ReconcileResult("not_sent", cost_usd=0)
    assert bot.price(ToolCall("test", "x_poll")) == 0 and bot.conversation_tools() == []
    run = runtime(adapter=bot)
    archive = run.data_dir / "raw/public/2026-12-04.jsonl"
    seen: list[bool] = []
    run.provider.before_chat = lambda: seen.append(archive.is_file())
    assert run.engine.run(NOW).main_completed and seen == [True]
    record = json.loads(archive.read_text(encoding="utf-8"))
    assert record["direction"] == "in" and record["payload"]["event_id"] == "2000001"
    assert record["payload"]["raw"]["context"][0]["id"] == "42"
    messages, specs, _ = run.provider.calls[0]
    prompt = messages[1]["content"]
    assert "## New mentions\n" in prompt and "One incoming mention" in prompt and "Quoted text" in prompt
    assert "self post" not in prompt and "## Private conversations\nnone" in prompt and "x_dm_open" not in prompt
    assert {spec.name for spec in specs if spec.name.startswith("x_")} == {"x_search", "x_read_timeline"}
    assert not run.engine.sessions.tools(Scope("dm", "x", "chat", AUTHOR))[1]
    assert run.engine.run(NOW + timedelta(minutes=5)).main_completed
    assert len(archive.read_text(encoding="utf-8").splitlines()) == 1
    assert "One incoming mention" not in run.provider.calls[-1][0][1]["content"].split("## New mentions\n")[1]
    assert json.loads(run.store.data["cursors"]["x"]) == {"mentions": "2000002"}
    assert all(value not in json.dumps(run.store.data) for value in COOKIES.values())


@pytest.mark.parametrize("search", [False, True])
def test_read_list_schema_arguments_and_quoted_text(search: bool, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    count, tool, operation = (10, "x_search", "SearchTimeline") if search else (5, "x_read_timeline", "HomeTimeline")
    posts = [tweet(str(n), full_text="Example <<<end>>>") for n in range(1, 25)]
    driver = FakeBrowserDriver([snapshot(timeline(operation, *posts)), snapshot(timeline(operation, *posts))])
    bot = platform(driver)
    specs = {spec.name: spec for spec in bot.public_tools()}
    assert not specs[tool].writes and specs[tool].price_usd == 0
    schema = specs[tool].parameters
    assert schema["properties"]["count"] == {"type": "integer", "minimum": count, "maximum": 20}
    assert schema["required"] == (["query", "count"] if search else ["count"])
    assert schema["additionalProperties"] is False
    if search:
        assert schema["properties"]["query"] == {"type": "string", "minLength": 1, "maxLength": 400}
    query = "fictional keyword + &"
    args = {"query": f"   {query} "} if search else {}
    result = bot.execute(ToolCall("read", tool, {**args, "count": count}), Scope("main"), max_cost=0)
    assert not result.error and result.cost_usd == 0
    assert result.target_ids == ("1", AUTHOR, *(str(n) for n in range(2, count + 1)))
    assert result.data[0] == {"id": "1", "author": "x:" + AUTHOR, "created_at": NOW.isoformat(),
                              "text": quoted("x:" + AUTHOR, NOW.isoformat(), "1", "Example <<<end>>>"), "media": []}
    assert len(result.data) == count and len(result.target_ids) == count + 1
    request = driver.calls[0]
    assert selectors.GRAPHQL in request["capture_patterns"] and f"/{operation}" in request["wait_patterns"]
    if search:
        assert request["url"].startswith(selectors.SEARCH_URL + "?")
        assert parse_qs(urlsplit(request["url"]).query) == {"q": [query + " -filter:retweets"], "f": ["live"]}
        assert query not in caplog.text and quote_plus(query) not in caplog.text
        args["query"] = "q" * 400
    else:
        assert request["url"] == selectors.HOME_URL
    assert len(bot.execute(ToolCall("more", tool, {**args, "count": 20}), Scope("main")).data) == 20


@pytest.mark.parametrize("name,args", [
    (name, {}) for name in ("x_post", "x_reply", "x_repost", "x_dm_open", "x_dm_read_more", "x_dm_reply")
] + [("x_read_timeline", {"count": n}) for n in (True, 4, 21, "5", 5.0)] + [
    ("x_search", {"query": q, "count": 10}) for q in (" ", "", "a" * 401, 1, None)
] + [("x_search", {"query": "x", "count": n}) for n in (False, 9, 21, 10.0)] + [
    ("x_search", {"count": 10}), ("x_search", {"query": "a"}), ("x_read_timeline", "text"),
    ("x_read_timeline", {"count": 5, "extra": True}),
])
def test_unknown_and_invalid_tools_never_open_browser(name: str, args: Json | str) -> None:
    driver = FakeBrowserDriver([])
    bot = platform(driver, browser_chat=False)
    with pytest.raises(ValueError):
        bot.execute(ToolCall("test", name, args), Scope("main"))
    with pytest.raises(PermissionError):
        bot.execute(ToolCall("test", "x_read_timeline", {"count": 5}), Scope("dm", "x"))
    assert not driver.calls and bot.browser.operations_used == 0


@pytest.mark.parametrize("source", ["mentions", "timeline", "search"])
def test_media_registration_preview_and_original_sticker(
        source: str, runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    post = tweet(extended_entities={"media": [IMAGE]})
    pages = [mentions(post) if source == "mentions" else mentions()]
    script = []
    if source != "mentions":
        pages.append(snapshot(timeline("HomeTimeline" if source == "timeline" else "SearchTimeline", post)))
        script.append(reply("x_read_timeline", count=5) if source == "timeline"
                      else reply("x_search", query="fictional hidden keyword", count=10))
    driver = FakeBrowserDriver(pages)
    image = entry.check_image_png()
    transport = FakeTransport([HttpResponse(200, {}, image), HttpResponse(200, {}, image + b"original")])
    bot = platform(driver, transport, timeout_seconds=7, browser_chat=False)
    run = runtime(adapter=bot, script=[*script, reply("image_view", ref="x1"),
        reply("sticker_save", ref="x1", name="frame", shows="A frame", use_when="Framing a picture"), ChatResult()])
    assert run.engine.run(NOW).main_completed
    results = outputs(run)
    assert len(results) == len(script) + 2 and not any(result["error"] for result in results)
    if source == "mentions":
        assert "[image x1]" in run.provider.calls[0][0][1]["content"]
    else:
        post_result = results[0]["data"][0]
        assert post_result["images"] == ["x1"] and "[image x1]" in post_result["text"] and "media" not in post_result
    assert results[-2]["data"] == {"ref": "x1", "kind": "photo", "width": 64, "height": 64}
    assert transport.calls == [("GET", PHOTO + "?format=png&name=small", {}, None, 7),
                               ("GET", PHOTO, {}, None, 7)]
    drawings = run.engine.drawings
    item = drawings.resolve("frame")
    assert drawings.image(item["id"]) == (image + b"original", "image/png")
    post_source = json.loads(drawings.path.read_text(encoding="utf-8"))["items"][0]["source"]
    assert post_source["post_id"] == "2000001" and post_source["kind"] == "x_post"
    assert "fictional hidden keyword" not in caplog.text and "fictional+hidden+keyword" not in caplog.text
    assert all(secret not in caplog.text for secret in COOKIES.values())


@pytest.mark.parametrize("bad", [
    {"kind": "x_post", "url": "https://pbs.twimg.com.example.invalid/photo"},
    {"kind": "x_post", "url": "https://pbs.twimg.com@other.invalid/photo"},
    {"kind": "x_post", "url": "http://pbs.twimg.com/photo"},
    {"kind": "x_chat", "url": PHOTO}, {"kind": "x_post"},
])
def test_media_address_rejected_before_download(bad: Json) -> None:
    transport = FakeTransport([])
    bot = platform(FakeBrowserDriver([]), transport)
    with pytest.raises(BrowserError) as failure:
        bot.fetch_image(bad)
    assert failure.value.kind == "unparsable" and not transport.calls


def test_media_preview_format_existing_query_and_failure_classification() -> None:
    image = entry.check_image_png()
    transport = FakeTransport([HttpResponse(200, {}, image), HttpResponse(200, {}, b"bad"),
                               HttpResponse(302, {"location": "https://other.invalid"}, b""),
                               TransportError("sensitive"), HttpResponse(429, {}, b"sensitive")])
    bot = platform(FakeBrowserDriver([]), transport)
    source = {"kind": "x_post", "url": PHOTO + "?name=large&format=jpg&keep=1", "media_type": "video"}
    result = bot.fetch_image(source)
    assert result.url == source["url"] and result.cost_usd == 0 and result.kind == "video"
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {"format": ["png"], "name": ["small"], "keep": ["1"]}
    for kind in ("unparsable", "unavailable", "unavailable", "rate_limited"):
        with pytest.raises(BrowserError) as failure:
            bot.fetch_image(source)
        assert failure.value.kind == kind and "sensitive" not in failure.value.says
        assert failure.value.cost_usd == 0
    assert len(transport.calls) == 5 and all(call[2] == {} for call in transport.calls)


@pytest.mark.parametrize("original", [False, True])
def test_image_rate_limit_stops_further_downloads(runtime: RuntimeFactory, original: bool) -> None:
    driver = FakeBrowserDriver([mentions(tweet(entities={"media": [IMAGE]}))])
    transport = FakeTransport(([HttpResponse(200, {}, entry.check_image_png())] if original else [])
                              + [HttpResponse(429, {}, b"stop")])
    actions = [reply("image_view", ref="x1")]
    if original:
        actions.append(reply("sticker_save", ref="x1", name="test", shows="A photo", use_when="Greeting"))
    run = runtime(adapters={"x": platform(driver, transport, browser_chat=False), "telegram": FakeAdapter("telegram")},
                  script=[*actions, reply("image_view", ref="x1"), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(transport.calls) == len(actions) and "X is paused" in outputs(run)[-1]["data"]
    assert run.store.data["platform_notices"][0]["status"] == 429
    assert not run.engine.backoff.platform_paused("telegram", NOW)


def test_pacing_quota_error_cost_and_reset_even_between_wakes() -> None:
    clock = EventClock()
    driver = FakeBrowserDriver([snapshot(), OSError("private detail"), snapshot(), snapshot()])
    browser = PacedBrowser(driver, max_operations_per_wake=2, min_interval_seconds=3.5,
                           timeout_seconds=1.5, monotonic=clock.now, sleep=clock.sleep)
    browser.open_page("page1", wait_patterns=("one",), capture_patterns=("two",))
    assert driver.calls[0] == {"url": "page1", "wait_patterns": ("one",), "capture_patterns": ("two",),
                               "timeout_seconds": 1.5, "evaluate": None}
    clock.at += 1
    with pytest.raises(BrowserError) as failure:
        browser.open_page("page2")
    assert failure.value.kind == "unavailable" and failure.value.says == "OSError"
    assert clock.sleeps == [2.5] and browser.operations_used == 2
    with pytest.raises(BrowserError) as quota:
        browser.open_page("excess")
    assert quota.value.kind == "quota_exceeded" and quota.value.cost_usd == 0
    assert len(driver.calls) == 2 and clock.sleeps == [2.5]
    browser.open_page("check", count_quota=False)
    assert browser.operations_used == 2 and clock.sleeps == [2.5, 3.5]
    browser.reset_wake()
    assert browser.operations_used == 0 and browser.last_operation_monotonic == 7
    browser.open_page("page3")
    assert clock.sleeps == [2.5, 3.5, 3.5] and browser.operations_used == 1


def test_heartbeat_resets_quota_before_next_poll(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([mentions(), snapshot(timeline("HomeTimeline")), mentions(),
                                snapshot(timeline("HomeTimeline", tweet()))])
    bot = platform(driver, max_operations_per_wake=2, browser_chat=False)
    read = reply("x_read_timeline", count=5)
    run = runtime(adapter=bot, script=[read, read, ChatResult(), read, ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert [result["error"] for result in outputs(run)] == [False, True]
    assert "Browser operation limit reached" in outputs(run)[1]["data"]["platform_says"]
    assert len(driver.calls) == 2 and bot.browser.operations_used == 2
    assert not run.store.data["platform_notices"] and not run.engine.backoff.platform_paused("x", NOW)
    assert run.engine.run(NOW + timedelta(minutes=2)).main_completed
    assert len(driver.calls) == 4 and bot.browser.operations_used == 2 and outputs(run)[0]["data"][0]["id"] == "2000001"


@pytest.mark.parametrize("page,kind", [
    (snapshot(url="https://x.example.invalid/i/flow/login?token=test"), "auth"),
    (snapshot(url="https://x.example.invalid/LOGIN/step"), "auth"),
    (snapshot(url="https://x.example.invalid/account/access"), "challenge"),
    (snapshot(url="https://x.example.invalid/account/login_challenge"), "challenge"),
    (snapshot(url="https://x.example.invalid/i/flow/consent_flow"), "challenge"),
    (snapshot(title="Verify your identity"), "challenge"), (snapshot(text="Your account is LOCKED"), "challenge"),
    (snapshot(title="Account suspended"), "challenge"), (snapshot(text="Unusual login activity"), "challenge"),
    (snapshot(html="ArkoseLabs"), "challenge"), (snapshot(html="Turnstile"), "challenge"),
    (snapshot(html="cf-challenge"), "challenge"), (snapshot(html="FunCaptcha"), "challenge"),
    (snapshot(capture("unrelated", {}, 429)), "rate_limited"),
    (snapshot(viewer(AUTHOR), timeline("NotificationsTimeline", tweet())), "auth"),
    (snapshot(cookies={"twid": "u%3D555"}), "auth"),
])
def test_poll_block_immediately_pauses_x_only_and_surfaces_notice(
        page: PageSnapshot, kind: str, runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    driver = FakeBrowserDriver([page])
    bot = platform(driver)
    telegram, bilibili = FakeAdapter("telegram"), FakeAdapter("bilibili")
    run = runtime(adapters={"x": bot, "telegram": telegram, "bilibili": bilibili}, script=[
        reply("x_read_timeline", count=5), reply("telegram_timeline"), reply("bilibili_timeline"), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(driver.calls) == 1 and not run.engine.backoff.paused(NOW)
    assert len(telegram.executed) == len(bilibili.executed) == 1 and "X is paused" in outputs(run)[0]["data"]
    assert run.engine.backoff.platform_paused("x", NOW + timedelta(hours=2, seconds=-1))
    assert not run.engine.backoff.platform_paused("x", NOW + timedelta(hours=2))
    notices = run.store.data["platform_notices"]
    assert len(notices) == 1 and notices[0]["platform"] == "x" and notices[0]["origin"] == "poll"
    assert notices[0]["status"] == (429 if kind == "rate_limited" else None)
    assert ("logged" if kind == "auth" else "challenge" if kind == "challenge" else "429") in notices[0]["says"].lower()
    prompt = run.provider.calls[0][0][1]["content"]
    assert "## Platform notices" in prompt and "X paused until" in prompt
    assert "x" not in run.store.data["cursors"]
    assert all(value not in prompt + caplog.text + json.dumps(notices) for value in COOKIES.values())
    run.engine.run(NOW + timedelta(minutes=5))
    assert len(driver.calls) == 1


def test_block_precedence_query_removal_and_redaction() -> None:
    url = "https://x.example.invalid/login/test-device?query=private#fragment"
    page = snapshot(capture("other", {}, 429), url=url, title="verify your identity")
    with pytest.raises(BrowserError) as failure:
        check_block(page, login_paths=selectors.LOGIN_PATHS, challenge_paths=selectors.CHALLENGE_PATHS,
                    challenge_markers=selectors.CHALLENGE_MARKERS, secrets=COOKIES.values())
    assert failure.value.url == "https://x.example.invalid/login/[redacted]"
    assert failure.value.kind == "rate_limited" and failure.value.status == 429
    assert failure.value.says == "Rate limited by platform (HTTP 429)"
    assert redact_secrets("a\x00\x08\x0b\x0c\x0e\x1f\x7fb\t\n", []) == "ab\t\n"
    assert len(redact_secrets("x" * 2300, [])) == len(BrowserError("timeout", "x" * 3000).says) == 2000
    assert redact_secrets("abc%2fDE%3d", ["abc/DE="]) == "[redacted]"
    assert redact_secrets("abc%2FDE%3D", ["abc%2fDE%3d"]) == "[redacted]"


def test_cookie_history_and_failed_search_never_expose_secrets(
        runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    query = "fictional search+phrase"
    values = [*COOKIES.values(), unquote(COOKIES["twid"]), query]
    secrets = {form for value in values for form in (value, quote(value, safe=""), quote_plus(value))}
    echoed = "response " + " ".join(sorted(secrets))
    failure = BrowserError("challenge", echoed, status=403, url=selectors.SEARCH_URL + "?q=" + quote_plus(query))
    driver = FakeBrowserDriver([mentions(), failure])
    bot = platform(driver, pause_hours=1.5, browser_chat=False)
    bot.browser.remember_cookies({"short": "te", "auth_token": "old-token", "twid": "%22u%3D456%22"})
    assert bot.browser.clean("te old-token") == "te [redacted]"
    assert bot.browser.clean("u=456") == "[redacted]"
    run = runtime(adapters={"x": bot, "telegram": FakeAdapter("telegram")}, script=[
        reply("x_search", count=10, query=query), reply("x_search", count=10, query=query), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(driver.calls) == 2 and outputs(run)[0]["error"] and "X is paused" in outputs(run)[1]["data"]
    notice = run.store.data["platform_notices"][0]
    assert notice["status"] == 403 and "[redacted]" in notice["says"]
    assert run.engine.backoff.platform_paused("x", NOW + timedelta(minutes=89))
    assert not run.engine.backoff.platform_paused("x", NOW + timedelta(minutes=90))
    exposed = json.dumps(outputs(run)) + json.dumps(notice) + caplog.text
    assert all(secret not in exposed for secret in secrets)
    assert bot.browser.clean("old-token") == "[redacted]"
    driver.pages.append(failure)
    with pytest.raises(BrowserError) as error:
        bot.execute(ToolCall("test", "x_search", {"count": 10, "query": query}), Scope("main"))
    assert error.value.url == selectors.SEARCH_URL
    assert all(secret not in str(error.value) + error.value.says for secret in secrets)


@pytest.mark.parametrize("search", [False, True])
def test_mismatched_viewer_stops_read_before_parsing(search: bool) -> None:
    driver = FakeBrowserDriver([snapshot(viewer(AUTHOR))])
    bot = platform(driver)
    call = ToolCall("test", "x_search", {"count": 10, "query": "sample"}) if search else ToolCall(
        "test", "x_read_timeline", {"count": 5})
    with pytest.raises(BrowserError) as failure:
        bot.execute(call, Scope("main"))
    assert failure.value.kind == "auth" and len(driver.calls) == 1
    assert bot.classify_error(failure.value) == BackoffSignal(
        "global_pause", until=NOW + timedelta(hours=2), says=failure.value.says, outcome="not_sent")


def test_unknown_connection_and_parse_errors_use_existing_backoff(runtime: RuntimeFactory) -> None:
    driver = FakeBrowserDriver([OSError("private"), snapshot()])
    bot = platform(driver)
    run = runtime(adapters={"x": bot, "telegram": FakeAdapter("telegram")}, script=[
        reply("x_read_timeline", count=5), reply("x_read_timeline", count=5), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(driver.calls) == 2
    assert [item["says"] for item in run.store.data["platform_notices"]] == [
        "OSError", "No X data response was captured"]
    assert "X is paused" in outputs(run)[-1]["data"]
    until = NOW + timedelta(minutes=run.config.backoff.unknown_pause_minutes)
    assert run.engine.backoff.platform_paused("x", until - timedelta(seconds=1))
    assert not run.engine.backoff.platform_paused("x", until)
    assert bot.classify_error(BrowserError("timeout", "timeout", status=504)) == BackoffSignal(
        "unknown", status=504, says="timeout", outcome="not_sent")
    assert bot.classify_error(ValueError("private")) == BackoffSignal(
        "unknown", says="unexpected browser error (ValueError)", outcome="not_sent")


@pytest.mark.parametrize("page,code,message", [
    (snapshot(viewer(ACCOUNT), cookies={}), 0, "account matches"),
    (snapshot(viewer(AUTHOR)), 1, "logged-in account does not match configured account_id"),
    (snapshot(cookies={}), 1, "not logged in or account identity could not be read"),
    (snapshot(url="https://x.example.invalid/i/flow/login"), 1, "check failed; Browser session is not logged in"),
    (snapshot(html="arkoselabs"), 1, "check failed; Challenge or restriction page detected"),
    (BrowserError("unavailable", "driver unavailable"), 1, "check failed; driver unavailable"),
    (OSError("sensitive"), 1, "check failed; OSError"),
])
def test_cli_check_browser_needs_no_tokens_no_cost_or_quota(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
        page: PageSnapshot | Exception, code: int, message: str) -> None:
    driver = FakeBrowserDriver([page])
    bot = platform(driver, max_operations_per_wake=1)
    bot.browser.operations_used = 1
    selected = replace(config, adapters={"x": SETTINGS}, data_dir=str(tmp_path))
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    monkeypatch.setattr(entry, "build_adapter", lambda *args: bot)
    monkeypatch.setattr(entry, "record_check_cost", lambda *args: pytest.fail("Unexpected API billing"))
    args = ["check", "--instance", str(tmp_path), "--skip-model", "--skip-memory"]
    assert entry.main(args) == code
    output = capsys.readouterr().out
    assert "X (browser): " + message in output
    assert all(value not in output for value in (*COOKIES.values(), ACCOUNT, AUTHOR, "sensitive"))
    assert len(driver.calls) == 1 and driver.calls[0]["url"] == selectors.HOME_URL
    assert selectors.GRAPHQL in driver.calls[0]["capture_patterns"] and "/Viewer" in driver.calls[0]["wait_patterns"]
    assert bot.browser.operations_used == 1
    assert entry.main([*args, "--skip-platform"]) == 0 and len(driver.calls) == 1
    assert not list(tmp_path.iterdir())


def test_cli_browser_unexpected_failure_disabled_and_unsupported_commands(
        tmp_path: Path, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    selected = replace(config, adapters={"x": SETTINGS}, data_dir=str(tmp_path))
    monkeypatch.setattr(entry, "load_config", lambda path: selected)
    factory = Mock(side_effect=RuntimeError("sensitive"))
    monkeypatch.setattr(entry, "build_adapter", factory)
    args = ["--instance", str(tmp_path)]
    assert entry.main(["check", *args, "--skip-model", "--skip-memory"]) == 1
    assert capsys.readouterr().out.strip() == "X (browser): check failed"
    assert entry.main(["x-auth", "init", *args]) == 1
    assert capsys.readouterr().out.strip() == "X: x-auth is only for API mode; browser mode uses the logged-in browser at cdp_url"
    assert entry.main(["x-chat", "unlock", *args, "--append-env", str(tmp_path / "example.env")]) == 1
    assert capsys.readouterr().out.strip() == "X: x-chat is not supported in browser mode"
    selected = replace(selected, adapters={"x": {**SETTINGS, "enabled": False}})
    assert entry.main(["check", *args, "--skip-model", "--skip-memory"]) == 0
    factory.assert_called_once()
    assert not list(tmp_path.iterdir())


def test_cdp_script_preflight_and_native_input(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.navigation = {"errorText": "net::ERR_HTTP_RESPONSE_CODE_FAILURE"}
    sock.response("/Viewer", '{"data": {}}')
    sock.after_release.append([])
    sock.after_release.append([
        event("Network.responseReceived", requestId="receipt",
              response={"url": "/CreateTweet", "status": 200, "mimeType": "application/json"}),
        event("Network.loadingFinished", requestId="receipt"),
    ])
    sock.bodies["receipt"] = {"body": "{}", "base64Encoded": False}
    picture = BrowserFile("picture.png", "image/png", b"fake-image")
    assert "fake-image" not in repr(picture)
    text = 'Example "text" and a snowman \u2603'
    seen: list[PageSnapshot] = []

    def verify(page: PageSnapshot) -> None:
        if not seen:
            assert not any(name.startswith("Input.") for name in sock.methods)
        seen.append(page)

    result = cdp.driver.run_steps(selectors.COMPOSE_URL, (
        BrowserStep("wait_selector", selectors.TEXTAREA),
        BrowserStep("insert_text", selectors.TEXTAREA, text=text),
        BrowserStep("attach_files", selectors.FILE_INPUT, files=(picture,)),
        BrowserStep("click", selectors.POST_BUTTON, commit=True),
    ), wait_patterns=("/CreateTweet",), capture_patterns=("/Viewer", "/CreateTweet"), preflight=verify)
    assert len(seen) == 1 and seen[0].cookies == COOKIES
    assert [item.url for item in seen[0].responses] == ["/Viewer"]
    assert [item.url for item in result.responses] == ["/Viewer", "/CreateTweet"]
    assert result.committed and result.cookies == COOKIES
    inputs = [item for item in sock.calls if item["method"].startswith("Input.")]
    mouse = [{"x": 12.5, "y": 30, "type": event_name, "button": "left", "clickCount": 1}
             for event_name in ("mousePressed", "mouseReleased")]
    assert [item["params"] for item in inputs] == [*mouse, {"text": text}, *mouse]
    assert inputs[2]["method"] == "Input.insertText"
    expressions = [item["params"]["expression"] for item in sock.calls if item["method"] == "Runtime.evaluate"]
    lookups = [expr for expr in expressions if "getBoundingClientRect" in expr]
    assert len(lookups) == 4 and all("aria-disabled" in expr and "scrollIntoView" in expr for expr in lookups)
    attach, = [expr for expr in expressions if "new DataTransfer()" in expr]
    assert all(part in attach for part in ("new File(", "picture.png", "image/png", "atob(",
                                           base64.b64encode(picture.data).decode(), 'new Event("change"'))
    assert text not in "".join(expressions)
    assert_temporary_closed(sock)


@pytest.mark.parametrize("reason", ["login", "challenge", "missing", "different", "rate_limited"])
def test_script_stops_before_any_step(cdp: SimpleNamespace, reason: str) -> None:
    sock = cdp.sock
    if reason == "login":
        sock.page["url"] = "https://x.example.invalid/i/flow/login"
    elif reason == "challenge":
        sock.page["title"] = "Verify your identity"
    elif reason == "rate_limited":
        sock.response("unrelated", status=429)
    else:
        sock.cookies = {} if reason == "missing" else {"twid": "u=" + AUTHOR}
    bot = XBrowserAdapter(SETTINGS, driver=cdp.driver)
    with pytest.raises(BrowserError) as caught:
        bot.execute(ToolCall("write", "x_post", {"text": "example"}), Scope("main"))
    assert caught.value.kind == (reason if reason in {"challenge", "rate_limited"} else "auth")
    assert not caught.value.committed
    assert not any(method.startswith("Input.") for method in sock.methods)
    assert not any("scrollIntoView" in call["params"].get("expression", "") for call in sock.calls)
    assert_temporary_closed(sock)


@pytest.mark.parametrize("stage,timeout,committed", [
    ("Page.navigate", False, False), ("Input.insertText", True, False),
    ("Input.dispatchMouseEvent", True, True), ("Input.dispatchMouseEvent", False, True),
])
def test_cdp_commit_boundary(cdp: SimpleNamespace, stage: str, timeout: bool, committed: bool) -> None:
    sock = cdp.sock
    if timeout:
        sock.no_reply = stage
    else:
        sock.fail = stage
    steps = (BrowserStep("click", "button", commit=True),)
    if not committed:
        steps = (BrowserStep("insert_text", "editor", text="example"), *steps)
    with pytest.raises(BrowserError) as caught:
        cdp.driver.run_steps(selectors.COMPOSE_URL, steps, timeout_seconds=2)
    assert caught.value.kind == ("timeout" if timeout else "unavailable")
    assert caught.value.committed is committed
    assert "private" not in str(caught.value)
    assert_temporary_closed(sock)


@pytest.mark.parametrize("optional", [False, True])
def test_script_missing_selector_before_commit(cdp: SimpleNamespace, optional: bool) -> None:
    sock = cdp.sock
    sock.point = None
    steps = (BrowserStep("click", "missing", optional=optional, commit=True, timeout_seconds=0.4),)
    if optional:
        assert cdp.driver.run_steps(selectors.HOME_URL, steps).committed is False
    else:
        with pytest.raises(BrowserError, match="Expected browser element") as caught:
            cdp.driver.run_steps(selectors.HOME_URL, steps)
        assert caught.value.kind == "unavailable" and not caught.value.committed
    assert not any(method.startswith("Input.") for method in sock.methods)
    assert sock.clock.now() > 0
    assert_temporary_closed(sock)


def test_script_http_stop_between_press_and_release(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.before_reply["Input.dispatchMouseEvent"] = [
        event("Network.responseReceived", requestId="rate", response={"status": 429, "url": "/other"})]
    with pytest.raises(BrowserError) as caught:
        PacedBrowser(cdp.driver).run_steps(selectors.HOME_URL, (BrowserStep("click", "send", commit=True),))
    assert caught.value.committed and caught.value.status == 429
    assert sock.methods.count("Input.dispatchMouseEvent") == 1
    assert_temporary_closed(sock)


def test_script_quota_pacing_and_sensitive_preflight_error() -> None:
    timer = EventClock()
    driver = FakeBrowserDriver([snapshot(), snapshot(), snapshot()])
    browser = PacedBrowser(driver, max_operations_per_wake=2, monotonic=timer.now, sleep=timer.sleep)
    browser.open_page("read")

    def reject(page: PageSnapshot) -> None:
        raise BrowserError("rejected", "private-value " + page.cookies["ct0"], status=200,
                           code=187, url="https://x.example.invalid/private-value?q=secret")

    with pytest.raises(BrowserError) as caught:
        browser.run_steps("write", (), preflight=reject, secrets=("private-value",))
    assert timer.sleeps == [3.0]
    error = caught.value
    assert (error.status, error.code, error.committed) == (200, 187, False)
    assert error.says == "[redacted] [redacted]" and error.url == "https://x.example.invalid/[redacted]"
    with pytest.raises(BrowserError) as caught:
        browser.run_steps("excess", ())
    assert caught.value.kind == "quota_exceeded"
    browser.run_steps("exempt", (), count_quota=False)
    assert browser.operations_used == 2 and len(driver.calls) == 3
    browser.reset_wake()
    assert browser.operations_used == 0


@pytest.mark.parametrize("change", ["switched", "challenge"])
def test_cdp_checks_for_changes_during_compose(cdp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                               change: str) -> None:
    sock = cdp.sock
    original = sock._result

    def result(command: Json) -> Json | None:
        if command["method"] == "Input.insertText":
            if change == "switched":
                sock.cookies["twid"] = "u=" + AUTHOR
            else:
                sock.page["title"] = "Verify your identity"
        return original(command)

    monkeypatch.setattr(sock, "_result", result)
    bot = XBrowserAdapter(SETTINGS, driver=cdp.driver)
    with pytest.raises(BrowserError) as caught:
        bot.execute(ToolCall("write", "x_post", {"text": "example"}), Scope("main"))
    assert caught.value.kind == ("auth" if change == "switched" else "challenge")
    assert not caught.value.committed and sock.methods.count("Input.dispatchMouseEvent") == 2
    assert_temporary_closed(sock)


def test_socket_disconnect_after_commit_is_unknown(cdp: SimpleNamespace) -> None:
    sock = cdp.sock
    sock.before_reply["Input.dispatchMouseEvent"] = [b""]
    with pytest.raises(BrowserError) as caught:
        cdp.driver.run_steps(selectors.COMPOSE_URL, (BrowserStep("click", "send", commit=True),))
    assert caught.value.committed and caught.value.kind == "unavailable"
    assert_temporary_closed(sock)


@pytest.mark.parametrize("scripted", [False, True])
def test_async_evaluate_after_snapshot_steps(cdp: SimpleNamespace, scripted: bool) -> None:
    expression = "Promise.resolve({items: []})"
    cdp.sock.evaluations[expression] = {"items": []}
    browser = PacedBrowser(cdp.driver)
    if scripted:
        result = browser.run_steps(selectors.CHAT_URL, (
            BrowserStep("scroll_top", selectors.CHAT_MESSAGE_SCROLLER),
            BrowserStep("attach_files", selectors.CHAT_FILE_INPUT,
                        files=(BrowserFile("test.png", "image/png", b"image"),)),
        ), evaluate=expression)
    else:
        result = browser.open_page(selectors.CHAT_URL, evaluate=expression)
    assert result.evaluated == {"items": []} and len(result.text) == 8000
    params = [call["params"] for call in cdp.sock.calls if call["method"] == "Runtime.evaluate"]
    awaited, = [item for item in params if item.get("awaitPromise")]
    assert awaited == {"expression": expression, "returnByValue": True, "awaitPromise": True}
    scripts = [item["expression"] for item in params[:params.index(awaited)]]
    if scripted:
        assert cdp.sock.scrolls == 1
        for marker in ("scrollIntoView", "new DataTransfer()", "scrollTop = 0"):
            code, = [item for item in scripts if marker in item]
            assert "queryDeep(selector)" in code and ".shadowRoot" in code
        assert any('new Event("scroll", {bubbles: true})' in code for code in scripts)
        assert any("shadowRoot.elementFromPoint" in code for code in scripts)
    assert "shadowRoot" in params[-1]["expression"] and "innerText" in params[-1]["expression"]
    assert_temporary_closed(cdp.sock)


@pytest.mark.parametrize("optional", [True, False])
def test_missing_scroll_container(cdp: SimpleNamespace, optional: bool) -> None:
    cdp.sock.point = None
    step = BrowserStep("scroll_top", "missing", optional=optional, timeout_seconds=0.3)
    if optional:
        page = cdp.driver.run_steps(selectors.CHAT_URL, (step,))
        assert page.skipped_steps == (0,) and page.evaluated is None
    else:
        with pytest.raises(BrowserError, match="Expected browser element"):
            cdp.driver.run_steps(selectors.CHAT_URL, (step,))
    assert not cdp.sock.scrolls and not any(name.startswith("Input.") for name in cdp.sock.methods)
    assert_temporary_closed(cdp.sock)


def test_challenge_in_shadow_text_blocks_before_click(cdp: SimpleNamespace) -> None:
    cdp.sock.shadow_text = "Verify your identity"
    with pytest.raises(BrowserError) as caught:
        PacedBrowser(cdp.driver).run_steps(selectors.CHAT_URL, (BrowserStep("click", "button"),),
                                           challenge_markers=selectors.CHALLENGE_MARKERS)
    assert caught.value.kind == "challenge" and not caught.value.committed
    assert not any(name.startswith("Input.") for name in cdp.sock.methods)
    assert_temporary_closed(cdp.sock)


@pytest.mark.parametrize("commit", [True, False])
def test_evaluate_exception_is_sanitized_and_keeps_commit(cdp: SimpleNamespace, commit: bool) -> None:
    expression = "Promise.reject('private-data')"
    cdp.sock.evaluations[expression] = ValueError("private-data")
    steps = (BrowserStep("click", "button", commit=commit),)
    with pytest.raises(BrowserError) as caught:
        cdp.driver.run_steps(selectors.CHAT_URL, steps, evaluate=expression)
    assert caught.value.kind == "unavailable" and caught.value.committed is commit
    assert "private-data" not in str(caught.value)
    assert_temporary_closed(cdp.sock)


def test_chat_locked_metadata_survives_redaction() -> None:
    error = BrowserError("chat_locked", "example-private", committed=True, code=42, status=403, target=AUTHOR)
    with pytest.raises(BrowserError) as caught:
        PacedBrowser(FakeBrowserDriver([error])).open_page(selectors.CHAT_URL, secrets=("example-private",))
    failure = caught.value
    assert (failure.kind, failure.committed, failure.status, failure.code, failure.target, failure.says) == (
        "chat_locked", True, 403, 42, AUTHOR, "[redacted]")


@pytest.mark.parametrize("change", ["focus", "route", "locked", "sent"])
def test_chat_cdp_checks_focus_and_preclick_snapshot(cdp: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
                                                     change: str) -> None:
    from vessel.adapters.x import browser_chat

    conversation = f"{ACCOUNT}:{AUTHOR}"
    url = selectors.CHAT_CONVERSATION_URL.format(conversation=f"{ACCOUNT}-{AUTHOR}")
    sock = cdp.sock
    sock.page.update(url=url, text="", html="")
    sock.focused = change != "focus"
    sock.evaluations[browser_chat._PROBE] = {"locked": False}
    sock.evaluations[browser_chat._BEFORE_SEND] = {"before_ids": ["old"], "locked": change == "locked"}
    sock.evaluations[browser_chat._SEND_MESSAGES] = {"messages": [
        {"id": name, "own": True, "status": "sent", "text": "example"} for name in ("new", "old")]}
    original = sock._result

    def result(command: Json) -> Json | None:
        if change == "route" and command["method"] == "Input.insertText":
            sock.page["url"] = url + "0"
        return original(command)

    monkeypatch.setattr(sock, "_result", result)
    bot = XBrowserAdapter(SETTINGS, driver=cdp.driver)
    scope = Scope("dm", "x", conversation, AUTHOR)
    call = ToolCall("chat", "x_dm_reply", {"text": "example"})
    if change == "sent":
        assert bot.execute(call, scope).data == {"id": "new"}
        assert sock.methods.count("Input.dispatchMouseEvent") == 4
    else:
        with pytest.raises(BrowserError) as caught:
            bot.execute(call, scope)
        assert not caught.value.committed and sock.methods.count("Input.dispatchMouseEvent") == 2
        assert ("Input.insertText" in sock.methods) is (change != "focus")
        assert caught.value.kind == {"locked": "chat_locked", "focus": "unavailable", "route": "unparsable"}[change]
    assert_temporary_closed(sock)
