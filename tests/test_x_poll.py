from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import NOW
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from vessel.adapters.x.errors import XError
from vessel.http import HttpResponse, TransportError
from vessel.types import Json, ToolCall


def state(*, mentions: str | None = "2000000", private: str | None = "3000000", **overrides: object) -> Json:
    return {"cursor": json.dumps({"mentions": mentions, "dm": private}), "progress": {}, "data": {}, "max_cost": 2, **overrides}


def query(transport: FakeTransport, index: int) -> dict[str, list[str]]:
    return parse_qs(urlsplit(transport.calls[index][1]).query)


def test_mentions_pagination_context_self_filter_and_actual_prices(tmp_path: Path) -> None:
    refs = [{"id": "2000007", "type": "quoted"}, {"id": "2000006", "type": "replied_to"}]
    transport = FakeTransport([
        response({"data": [post("2000009", referenced_tweets=refs), post("2000008", author_id="1000002")],
                  "includes": {"tweets": [post("2000007", text="quoted example"), post("2000006", text="original example")]},
                  "meta": {"next_token": "page2"}}),
        response({"data": [post("2000005")]}),
    ])
    platform = adapter(tmp_path, transport)
    first = platform.poll(state(max_cost=0.08))
    assert [item.event_id for item in first.events] == ["2000009"]
    assert first.events[0].ref_id == "2000006"
    assert [item["text"] for item in first.events[0].raw["context"]] == ["quoted example", "original example"]
    assert not first.reached_cursor and json.loads(first.cursor)["mentions"] == "2000000"
    assert first.progress["mentions"]["next_token"] == "page2"
    assert first.cost_usd == pytest.approx(0.02)
    assert query(transport, 0)["since_id"] == ["2000000"]
    assert query(transport, 0)["expansions"] == ["referenced_tweets.id"]
    assert "user.fields" not in query(transport, 0)
    second = platform.poll(state(progress=first.progress, data=platform.data))
    assert second.reached_cursor and second.progress == {}
    assert json.loads(second.cursor) == {"mentions": "2000009", "dm": "3000000"}
    assert query(transport, 1)["pagination_token"] == ["page2"]
    assert query(transport, 1)["since_id"] == ["2000000"]
    assert len(transport.calls) == 2 and second.cost_usd == 0.005


@pytest.mark.parametrize("partial,complete", [
    ({"resource_type": "tweet", "resource_id": "2000007"}, True),
    ({"parameter": "referenced_tweets.id"}, True),
    ({"resource_type": "tweet", "resource_id": "2000009"}, False),
    ({"parameter": "since_id"}, False),
])
def test_partial_mention_errors_only_expansions_can_commit(tmp_path: Path, partial: Json, complete: bool) -> None:
    transport = FakeTransport([response({"data": [post("2000009", referenced_tweets=[{"id": "2000007", "type": "replied_to"}])],
                                        "errors": [partial]})])
    result = adapter(tmp_path, transport).poll(state())
    assert len(result.events) == 1 and result.events[0].raw["context"] == []
    assert result.events[0].ref_id == "2000007"
    assert result.reached_cursor is complete
    if not complete:
        assert result.progress["mentions"] == {"latest": "2000000", "next_token": None, "done": False}
        assert json.loads(result.cursor)["mentions"] == "2000000"


def test_mention_page_admission_covers_both_context_posts(tmp_path: Path) -> None:
    transport = FakeTransport([])
    result = adapter(tmp_path, transport).poll(state(max_cost=0.05))
    assert not transport.calls and not result.reached_cursor and result.cost_usd == 0


@pytest.mark.parametrize("received_page", [False, True])
@pytest.mark.parametrize("failure,uncertain", [
    (response({"detail": "rate limited"}, 429), False),
    (response({"detail": "unavailable"}, 503), False),
    (TransportError("simulated timeout"), True),
    (HttpResponse(200, {}, b"not JSON"), True),
    (response({"data": [post(author_id=None, created_at=None)]}), True),
])
def test_poll_failure_bills_received_pages_and_only_uncertain_failed_page(
        tmp_path: Path, received_page: bool, failure: HttpResponse | Exception, uncertain: bool) -> None:
    replies = [response({"data": [post()], "includes": {"tweets": [post("1999999")]},
                         "meta": {"next_token": "page2"}})] if received_page else []
    transport = FakeTransport([*replies, failure])
    platform = adapter(tmp_path, transport, poll={"mention_page_size": 5})
    with pytest.raises(XError) as caught:
        platform.poll(state())
    # A mention page may include both a replied-to post and a quoted post per item.
    assert caught.value.cost_usd == pytest.approx((0.01 if received_page else 0) + (0.075 if uncertain else 0))
    assert len(transport.calls) == (2 if received_page else 1)


def test_mentions_and_context_decode_html_entities(tmp_path: Path) -> None:
    text = "A &amp; B &lt; C &gt; D"
    refs = [{"type": "replied_to", "id": "1999999"}, {"type": "quoted", "id": "1999998"}]
    transport = FakeTransport([
        response({"data": [post(text=text, referenced_tweets=refs)],
                  "includes": {"tweets": [post("1999999", text=text), post("1999998", text=text)]}}),
    ])
    result = adapter(tmp_path, transport).poll(state())
    mention, = result.events
    assert mention.text == "A & B < C > D"
    assert all(item["text"] == "A & B < C > D" for item in mention.raw["context"])
