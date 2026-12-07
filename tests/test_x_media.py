"""X media uploads, cached IDs, partial charges and scoped normalization."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.images import PNG
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import ACCESS, adapter, post
from tests.test_sessions import reply
from vessel.adapters.x.errors import XError
from vessel.config import InstanceConfig
from vessel.core.session import Limits
from vessel.core.state import StateStore
from vessel.http import HttpResponse, TransportError
from vessel.types import ChatResult, Json, Scope, ToolCall


def image_source(identity: str) -> tuple[bytes, str]:
    return PNG + identity.encode("ascii"), "image/png"


def upload(identity: str) -> HttpResponse:
    return response({"data": {"id": identity}})


def test_like_is_absent_but_price_key_remains(tmp_path: Path) -> None:
    platform = adapter(tmp_path, FakeTransport([]), prices={"like": 0.03})
    assert "x_like" not in {spec.name for spec in platform.public_tools() + platform.conversation_tools()}
    assert platform.prices["like"] == 0.03 and platform.prices["media_upload"] == 0.015
    with pytest.raises(ValueError):
        platform.price(ToolCall("old", "x_like", {"target_id": "2000001"}))
    with pytest.raises(ValueError):
        platform.execute(ToolCall("old", "x_like", {"target_id": "2000001"}), Scope("main"))


@pytest.mark.parametrize("name", ["x_post", "x_reply"])
def test_post_reply_uploads_and_payloads(tmp_path: Path, name: str) -> None:
    result = {"id": "2000001"}
    transport = FakeTransport([upload("5000001"), upload("5000002"), response({"data": result})])
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    args = {"text": "example", "images": ["d0001", "d0002"]}
    if name == "x_reply":
        args["target_id"] = "2000000"
    scope = Scope("main")
    call = ToolCall("send", name, args)
    assert platform.price(call) == pytest.approx(0.045)
    sent = platform.execute(call, scope)
    assert sent.cost_usd == pytest.approx(0.045) and sent.data == result
    category = "tweet_image"
    for index in range(2):
        assert transport.calls[index][1].endswith("/2/media/upload")
        assert transport.body(index) == {"media": base64.b64encode(PNG + f"d{index + 1:04d}".encode()).decode("ascii"), "media_category": category}
    body = transport.body(2)
    assert body["media"] == {"media_ids": ["5000001", "5000002"]}
    if name == "x_reply":
        assert body["reply"] == {"in_reply_to_tweet_id": "2000000"}
    assert platform.data["media"]["d0001:" + category] == {"id": "5000001", "at": NOW.isoformat()}


@pytest.mark.parametrize("age,uploads", [(0, 1), (23, 1), (24, 2), (25, 2)])
def test_upload_cache_reuse_and_expiry(tmp_path: Path, age: int, uploads: int) -> None:
    replies = [upload("5000001"), response({"data": {"id": "2000001"}})]
    if uploads == 2:
        replies.append(upload("5000002"))
    replies.append(response({"data": {"id": "2000002"}}))
    transport = FakeTransport(replies)
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    call = ToolCall("send", "x_post", {"images": ["d0001"]})
    assert platform.execute(call, Scope("main")).cost_usd == pytest.approx(0.03)
    platform.clock = lambda: NOW + timedelta(hours=age)
    result = platform.execute(call, Scope("main"))
    assert result.cost_usd == pytest.approx(0.015 if uploads == 1 else 0.03)
    assert sum(url.endswith("/2/media/upload") for _, url, _, _, _ in transport.calls) == uploads
    assert platform.price(call) == pytest.approx(0.03)


@pytest.mark.parametrize("failed", [False, True])
def test_upload_prunes_expired_media_across_categories(tmp_path: Path, failed: bool) -> None:
    transport = FakeTransport([response({"detail": "upload refused"}, 400)] if failed else
                              [response({"data": {"id": "2000001"}})])
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    cache = {
        "d0001:tweet_image": {"id": "5000001", "at": NOW.isoformat()},
        "d0002:tweet_image": {"id": "5000002", "at": (NOW - timedelta(hours=24)).isoformat()},
        "d0003:dm_image": {"id": "5000003", "at": (NOW - timedelta(days=2)).isoformat()},
        "d0004:dm_image": {"id": "5000004", "at": (NOW - timedelta(hours=23)).isoformat()},
    }
    platform.data["media"] = cache
    checkpoints: list[set[str]] = []
    platform.media_checkpoint = lambda: checkpoints.append(set(cache))
    call = ToolCall("post", "x_post", {"images": ["d0005" if failed else "d0001"]})
    if failed:
        with pytest.raises(XError):
            platform.execute(call, Scope("main"))
    else:
        assert platform.execute(call, Scope("main")).cost_usd == pytest.approx(0.015)
    assert set(cache) == {"d0001:tweet_image", "d0004:dm_image"}
    assert checkpoints == [set(cache)]
    assert len(transport.calls) == 1
    assert transport.calls[0][1].endswith("/2/media/upload" if failed else "/2/tweets")


def test_second_upload_failure_stops_and_charges_one(tmp_path: Path) -> None:
    transport = FakeTransport([upload("5000001"), response({"detail": "second image rejected " + ACCESS}, 400)])
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    with pytest.raises(XError) as caught:
        platform.execute(ToolCall("post", "x_post", {"images": ["d0001", "d0002", "d0003"]}), Scope("main"))
    error = caught.value
    assert error.status == 400 and "second image rejected" in error.says and ACCESS not in error.says
    assert error.cost_usd == 0.015 and not error.writes and len(transport.calls) == 2
    assert platform.classify_error(error).outcome == "not_sent"
    assert list(platform.data["media"]) == ["d0001:tweet_image"]


def test_upload_timeout_does_not_require_post_reconciliation(tmp_path: Path) -> None:
    transport = FakeTransport([upload("5000001"), TransportError("simulated upload timeout")])
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    with pytest.raises(XError) as caught:
        platform.execute(ToolCall("post", "x_post", {"images": ["d0001", "d0002"]}), Scope("main"))
    assert caught.value.cost_usd == 0.015 and platform.classify_error(caught.value).outcome == "not_sent"


def test_no_vessel_count_limit_and_vendor_rejection_is_preserved(tmp_path: Path) -> None:
    transport = FakeTransport([*[upload(str(5000001 + index)) for index in range(5)],
                               response({"detail": "vendor image count limit exceeded"}, 400)])
    platform = adapter(tmp_path, transport)
    platform.media_source = image_source
    with pytest.raises(XError) as caught:
        platform.execute(ToolCall("post", "x_post", {"images": [f"d{index:04d}" for index in range(1, 6)]}), Scope("main"))
    assert len(transport.calls) == 6 and len(transport.body(5)["media"]["media_ids"]) == 5
    assert caught.value.cost_usd == pytest.approx(0.075) and "vendor image count limit exceeded" in caught.value.says


def test_source_is_required_and_empty_text_without_images_is_invalid(tmp_path: Path) -> None:
    transport = FakeTransport([])
    platform = adapter(tmp_path, transport)
    with pytest.raises(XError, match="X HTTP 400"):
        platform.execute(ToolCall("post", "x_post", {"images": ["d0001"]}), Scope("main"))
    for args in ({}, {"text": ""}, {"text": "  ", "images": []}):
        with pytest.raises(ValueError):
            platform.execute(ToolCall("post", "x_post", args), Scope("main"))
    assert not transport.calls


def test_unknown_drawing_does_not_reserve_or_record_attempt(runtime: RuntimeFactory, tmp_path: Path,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport))
    reserve_calls: list[str] = []
    monkeypatch.setattr(run.engine.budget, "reserve", lambda pool, amount, now: reserve_calls.append(pool))
    run.store.data["session_rounds"]["main"] = "example-round"
    spec = next(tool for tool in run.adapter.public_tools() if tool.name == "x_post")
    limits = Limits()
    result = run.engine.sessions._platform(ToolCall("post", "x_post", {"images": ["d9999"]}), Scope("main"),
                                          run.adapter, spec, [], NOW, limits)
    assert result.error and not reserve_calls and not run.store.data["attempts"] and limits.actions == 0 and not transport.calls


def test_core_normalizes_name_persists_cache_and_settles_partial_failure(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), upload("5000001"), response({"detail": "second refused"}, 400)])
    platform = adapter(tmp_path / "credentials", transport)
    run = runtime(adapter=platform, script=[reply("x_post", images=["wave", "d0002"]), ChatResult()])
    run.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    run.engine.drawings.add(PNG, "image/png", {})
    run.engine.run(NOW)
    assert len(transport.calls) == 3 and not run.store.data["attempts"]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_post"]) == 0.015
    assert "second refused" in run.provider.calls[1][0][-1]["content"]
    records = [json.loads(line) for path in run.ledger.root.rglob("*.jsonl") for line in path.read_text(encoding="utf-8").splitlines()]
    assert records[0]["payload"]["call"]["arguments"]["images"] == ["d0001", "d0002"]
    assert StateStore(run.data_dir).data["adapter_data"]["x"]["media"]["d0001:tweet_image"]["id"] == "5000001"
    assert not run.engine.budget.current(NOW)["reservations"]


def test_names_and_ids_have_same_action_fingerprint(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), upload("5000001"), response({"data": {"id": "2000001"}})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", images=["wave"]),
                  reply("x_post", images=["d0001"]), ChatResult()])
    run.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    run.engine.run(NOW)
    assert len(transport.calls) == 3 and len(run.store.data["completed_actions"]) == 1


def test_partial_upload_can_retry_immediately_and_reuses_first_media(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), upload("5000001"), response({"detail": "second refused"}, 400),
                               upload("5000002"), response({"data": {"id": "2000001"}})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", images=["d0001", "d0002"]),
                  reply("x_post", images=["d0001", "d0002"]), ChatResult()])
    run.engine.drawings.add(PNG, "image/png", {})
    run.engine.drawings.add(PNG, "image/png", {})
    run.engine.run(NOW)
    assert len(transport.calls) == 5
    assert transport.body(4)["media"] == {"media_ids": ["5000001", "5000002"]}
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_post"]) == pytest.approx(0.045)


@pytest.mark.parametrize("name", ["x_post", "x_reply"])
@pytest.mark.parametrize("change,expected", [({}, "sent"), ({"attachments": {}}, "not_sent"),
    ({"created_at": (NOW - timedelta(seconds=1)).isoformat()}, "not_sent"),
    ({"author_id": "1000009", "sender_id": "1000009"}, "not_sent")])
def test_image_only_reconciliation_checks_own_time_and_attachments(tmp_path: Path, name: str, change: Json, expected: str) -> None:
    factory = post
    item = factory(**{"text": "", "author_id": "1000002", "sender_id": "1000002",
                      "attachments": {"media_keys": ["media-example"]},
                      "referenced_tweets": [{"type": "replied_to", "id": "2000000"}], **change})
    transport = FakeTransport([response({"data": [item]})])
    platform = adapter(tmp_path, transport)
    attempt = {"record": {"ts": NOW.isoformat(), "payload": {"call": {"name": name, "arguments": {
        "text": "", "images": ["d0001"], "target_id": "2000000", "recipient_id": "1000003"}}}}}
    assert platform.reconcile(attempt, NOW + timedelta(minutes=2)).status == expected
    assert "attachments" in transport.calls[0][1]


def test_media_post_unknown_result_keeps_actual_upload_cost_for_recovery(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({}), upload("5000001"), response({"detail": "send unavailable"}, 503),
                               response({"data": [post(author_id="1000002", text="", attachments={"media_keys": ["media-example"]})]})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", images=["d0001"])])
    run.engine.drawings.add(PNG, "image/png", {})
    run.engine.run(NOW)
    attempt = next(iter(run.store.data["attempts"].values()))
    assert attempt["status"] == "pending_reconciliation" and attempt["cost_usd"] == pytest.approx(0.03)
    assert attempt["media"]["d0001"]["id"] == "5000001"
    run.engine.sessions.recover(NOW + timedelta(minutes=2))
    assert not run.store.data["attempts"]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["x_post"]) == pytest.approx(0.03)


def test_dry_run_sends_no_media(runtime: RuntimeFactory, tmp_path: Path) -> None:
    transport = FakeTransport([response({})])
    run = runtime(adapter=adapter(tmp_path / "credentials", transport), script=[reply("x_post", images=["wave"]), ChatResult()])
    run.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    dry = runtime(adapter=run.adapter, dry_run=True, data_dir=run.data_dir,
                  script=[reply("x_post", images=["wave"]), ChatResult()])
    dry.engine.run(NOW)
    assert len(transport.calls) == 1 and not dry.engine.budget.current(NOW)["spent"].get("x_post")
