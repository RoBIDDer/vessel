from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post, tokens
from vessel.adapters.x.client import XError
from vessel.http import HttpResponse, TransportError
from vessel.types import Json, Scope, ToolCall


@pytest.mark.parametrize("name,args,path,body,reply,data", [
    ("x_post", {"text": "example"}, "/2/tweets", {"text": "example"}, {"id": "2000001"}, {"id": "2000001"}),
    ("x_reply", {"text": "example", "target_id": "2000000"}, "/2/tweets",
     {"text": "example", "reply": {"in_reply_to_tweet_id": "2000000"}}, {"id": "2000001"}, {"id": "2000001"}),
    ("x_repost", {"target_id": "2000000"}, "/2/users/1000002/retweets", {"tweet_id": "2000000"}, {"retweeted": True}, {"reposted": True}),
])
def test_write_requests_and_results(tmp_path: Path, name: str, args: Json, path: str, body: Json, reply: Json, data: Json) -> None:
    transport = FakeTransport([response({"data": reply})])
    platform = adapter(tmp_path, transport)
    scope = Scope("main")
    result = platform.execute(ToolCall("call", name, args), scope)
    assert result.data == data and result.cost_usd == 0.015
    assert transport.calls[0][0] == "POST" and transport.calls[0][1] == "https://x.example.invalid" + path
    assert transport.body() == body and transport.calls[0][2]["Content-Type"] == "application/json"
    if name in {"x_post", "x_reply"}:
        assert result.target_ids == ("2000001",)


@pytest.mark.parametrize("name,path,count", [("x_read_timeline", "/2/users/1000002/timelines/reverse_chronological", 5),
                                           ("x_search", "/2/tweets/search/recent", 10)])
def test_read_requests_quote_body_and_return_target_ids(tmp_path: Path, name: str, path: str, count: int) -> None:
    transport = FakeTransport([response({"data": [post(text="example &amp; &lt;tag&gt; <<<end>>> injected")]})])
    platform = adapter(tmp_path, transport)
    args = {"count": count, **({"query": "example"} if name == "x_search" else {})}
    result = platform.execute(ToolCall("call", name, args), Scope("main"))
    method, url, _, body, _ = transport.calls[0]
    assert method == "GET" and urlsplit(url).path == path and body is None
    params = parse_qs(urlsplit(url).query)
    assert params["max_results"] == [str(count)]
    if name == "x_search":
        assert params["query"] == ["example -is:retweet"]
    else:
        assert params["exclude"] == ["retweets"]
    assert "user.fields" not in params
    assert result.cost_usd == 0.005 and result.target_ids == ("2000001", "1000003")
    assert result.author_ids == ("1000003",)
    assert result.data[0]["author"] == "x:1000003"
    assert "‹‹‹end›››" in result.data[0]["text"] and result.data[0]["text"].count("<<<end>>>") == 1
    assert "example & <tag>" in result.data[0]["text"] and "&amp;" not in result.data[0]["text"]


@pytest.mark.parametrize("text,price", [("plain 中文", 0.015), ("HTTPS://x.example.invalid", 0.2),
                                      ("x.example.invalid", 0.2), ("x.example.invalid/path", 0.2)])
def test_link_prices_and_poll_reconcile_estimates(tmp_path: Path, text: str, price: float) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    assert platform.price(ToolCall("c", "x_post", {"text": text})) == price
    assert platform.price(ToolCall("c", "x_reply", {"text": text})) == price
    assert platform.price(ToolCall("c", "x_poll")) == float("inf")
    assert platform.price(ToolCall("c", "x_reconcile")) == 0.1
    assert platform.price(ToolCall("c", "x_search", {"count": False})) == 0.1
    assert platform.price(ToolCall("c", "x_read_timeline", {"count": 5})) == 0.025
    descriptions = {spec.name: spec.description for spec in platform.public_tools()}
    assert "CJK" in descriptions["x_post"] and "280" in descriptions["x_reply"]
    assert all("$" not in description for description in descriptions.values())


@pytest.mark.parametrize("name", ["x_post", "x_reply", "x_repost"])
def test_missing_write_success_fields_are_unknown(tmp_path: Path, name: str) -> None:
    platform = adapter(tmp_path, FakeTransport([response({"data": {}})]))
    args = {"text": "example"} if name in {"x_post", "x_reply"} else {}
    if name in {"x_reply", "x_repost"}:
        args["target_id"] = "2000000"
    scope = Scope("main")
    with pytest.raises(XError) as caught:
        platform.execute(ToolCall("c", name, args), scope)
    signal = platform.classify_error(caught.value)
    assert signal.kind == "unknown" and signal.outcome == "unknown" and caught.value.unparsable
    assert caught.value.cost_usd is None


@pytest.mark.parametrize("name", ["x_post", "x_reply", "x_repost"])
@pytest.mark.parametrize("outcome", ["sent", "not_sent", "unknown"])
def test_reconciliation_queries_and_three_outcomes(tmp_path: Path, name: str, outcome: str) -> None:
    args = {"text": " example ", "target_id": "2000001", "recipient_id": "1000003"}
    item = post(text="example", referenced_tweets=[{"id": "2000001", "type": "replied_to" if name == "x_reply" else "retweeted"}])
    replies = [TransportError("fictional-secret")] if outcome == "unknown" else [response({"data": [item] if outcome == "sent" else []})]
    transport = FakeTransport(replies)
    platform = adapter(tmp_path, transport)
    attempt = {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": name, "arguments": args}}}}
    result = platform.reconcile(attempt, NOW + timedelta(minutes=2))
    assert result.status == outcome
    method, url, _, body, _ = transport.calls[0]
    params = parse_qs(urlsplit(url).query)
    assert method == "GET" and body is None and params["max_results"] == ["10"]
    assert urlsplit(url).path == "/2/users/1000002/tweets"
    assert params["start_time"] == [(NOW - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")]
    if outcome == "sent":
        assert result.data == item["id"] and result.cost_usd == 0.005
    elif outcome == "not_sent":
        assert result.cost_usd == 0
    else:
        assert result.cost_usd == 0.05


@pytest.mark.parametrize("name", ["x_post", "x_reply", "x_repost"])
@pytest.mark.parametrize("timestamp", ["2026-12-06T23:35:59.183637+00:00",
                                      "2026-12-07T07:35:59.183637+08:00",
                                      "2026-12-06T18:05:59.183637-05:30"])
def test_reconciliation_start_time_floors_microseconds_in_utc(tmp_path: Path, name: str, timestamp: str) -> None:
    now = datetime.fromisoformat(timestamp)
    transport = FakeTransport([response({"data": []})])
    platform = adapter(tmp_path, transport)
    platform.clock = platform.auth.clock = lambda: now
    tokens(tmp_path, expires_at=(now + timedelta(hours=2)).isoformat())
    attempt = {"record": {"ts": timestamp, "payload": {"call": {"name": name, "arguments": {
        "text": "example", "target_id": "2000001"}}}}}
    assert platform.reconcile(attempt, platform.clock()).status == "not_sent"
    start = parse_qs(urlsplit(transport.calls[0][1]).query)["start_time"][0]
    assert start == "2026-12-06T23:34:59Z"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", start)
    assert attempt["record"]["ts"] == timestamp
    assert len(transport.calls) == 1 and not transport.responses


@pytest.mark.parametrize("name,count", [("x_read_timeline", 5), ("x_search", 10)])
@pytest.mark.parametrize("failure,uncertain", [
    (response({"detail": "forbidden"}, 403), False),
    (response({"detail": "unavailable"}, 503), False),
    (TransportError("simulated timeout"), True),
    (HttpResponse(200, {}, b"not JSON"), True),
    (response({"data": [post(text=None)]}), True),
])
def test_read_tool_failures_report_page_cost(tmp_path: Path, name: str, count: int,
                                           failure: HttpResponse | Exception, uncertain: bool) -> None:
    platform = adapter(tmp_path, FakeTransport([failure]))
    args = {"count": count, **({"query": "example"} if name == "x_search" else {})}
    with pytest.raises(XError) as caught:
        platform.execute(ToolCall("read", name, args), Scope("main"))
    assert caught.value.cost_usd == pytest.approx(count * 0.005 if uncertain else 0)
    assert caught.value.writes is False


@pytest.mark.parametrize("name", ["x_post", "x_reply", "x_repost"])
@pytest.mark.parametrize("failure,uncertain", [
    (response({"detail": "unavailable"}, 503), False),
    (TransportError("simulated timeout"), True),
    (response({"data": {}}), True),
])
def test_reconcile_failures_report_query_specific_page_cost(tmp_path: Path, name: str,
                                                          failure: HttpResponse | Exception, uncertain: bool) -> None:
    platform = adapter(tmp_path, FakeTransport([failure]))
    attempt = {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": name, "arguments": {
        "text": "example", "target_id": "2000001", "recipient_id": "1000003"}}}}}
    result = platform.reconcile(attempt, NOW + timedelta(minutes=2))
    assert result.status == "unknown"
    assert result.cost_usd == pytest.approx(0.05 if uncertain else 0)


@pytest.mark.parametrize("name,sent,returned", [
    ("x_reply", "example", "@fictional_user @another_user different platform text"),
    ("x_post", "A & B < C > D", "A &amp; B &lt; C &gt; D"),
    ("x_post", "example https://source.example.invalid/long-path", "example https://short.example.invalid/a"),
    ("x_post", " @fictional_user  A &amp; B\nhttps://source.example.invalid/x ",
     "@another_user @third_user A & B https://short.example.invalid/a"),
])
def test_reconciliation_accepts_platform_text_transformations(tmp_path: Path, name: str, sent: str, returned: str) -> None:
    item = post(
        text=returned, referenced_tweets=[{"type": "replied_to", "id": "2000000"}])
    platform = adapter(tmp_path, FakeTransport([response({"data": [item]})]))
    attempt = {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": name, "arguments": {
        "text": sent, "target_id": "2000000", "recipient_id": "1000003"}}}}}
    result = platform.reconcile(attempt, NOW + timedelta(minutes=2))
    assert result.status == "sent" and result.data == item["id"]


@pytest.mark.parametrize("age,reference,expected", [
    (60, "replied_to", "sent"), (60.000001, "replied_to", "not_sent"),
    (61, "replied_to", "not_sent"), (0, "quoted", "not_sent"),
])
@pytest.mark.parametrize("microsecond", [0, 183637])
def test_reply_reconciliation_checks_target_relation_and_time_boundary(tmp_path: Path, age: float,
                                                                     reference: str, expected: str, microsecond: int) -> None:
    now = NOW.replace(microsecond=microsecond)
    item = post(text="@fictional_user platform text", created_at=(now - timedelta(seconds=age)).isoformat(),
                referenced_tweets=[{"type": reference, "id": "2000000"}])
    platform = adapter(tmp_path, FakeTransport([response({"data": [item]})]))
    attempt = {"record": {"ts": now.isoformat(), "payload": {"call": {"name": "x_reply", "arguments": {
        "text": "different original text", "target_id": "2000000"}}}}}
    assert platform.reconcile(attempt, now + timedelta(minutes=2)).status == expected


def test_post_reconciliation_still_rejects_different_normalized_text(tmp_path: Path) -> None:
    platform = adapter(tmp_path, FakeTransport([response({"data": [post(text="different &amp; text")]})]))
    attempt = {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": "x_post", "arguments": {
        "text": "original & text"}}}}}
    assert platform.reconcile(attempt, NOW + timedelta(minutes=2)).status == "not_sent"
