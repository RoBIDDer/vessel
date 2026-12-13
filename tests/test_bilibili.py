"""M19 read-only tools, signing, request limits and isolation. No live services."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes import FakeAdapter
from tests.fakes.bilibili import (
    BV, COVER, DEVICE, IMG_KEY, LOGIN, SESS, SETTINGS, SUB_KEY, UID, detail, nav, ok, platform, player, save_login, view,
)
from tests.fakes.clock import EventClock
from tests.fakes.groups import GROUP, GroupAdapter
from tests.fakes.transport import FakeTransport, response
from tests.test_sessions import reply
from vessel.__main__ import check_image_png
from vessel.adapters import build_adapter
from vessel.adapters.bilibili import BilibiliAdapter
from vessel.adapters.bilibili.adapter import NOTICE
from vessel.adapters.bilibili.client import BilibiliError, HEADERS
from vessel.adapters.bilibili.wbi import extract_key, mixin_key, sign_params
from vessel.config import ConfigError, InstanceConfig, adapter_config
from vessel.core.incoming import IncomingImages
from vessel.core.session import Limits
from vessel.http import HttpResponse, TransportError
from vessel.images.common import MAX_IMAGE_BYTES
from vessel.types import ChatResult, Json, PollResult, Scope, ToolCall, ToolResult, ToolSpec


SPI = ok({"b_3": "anonymous-device"})
LINK = "https://www.bilibili.com/video/" + BV + "/?p=2&extra=example"
PUBLIC = {"bilibili_search", "bilibili_popular", "bilibili_video", "bilibili_subtitle", "bilibili_comments"}
SHARED = PUBLIC - {"bilibili_search", "bilibili_popular"}
SEARCH_ITEM = {"bvid": BV, "title": '<em class="keyword">Example</em> &amp; <i>test</i> <<<end>>>\x00',
               "description": "x" * 201, "author": "Author\x7f", "pubdate": int(NOW.timestamp()), "duration": "2:12",
               "play": 9, "review": 5, "pic": "//" + COVER}


def query(transport: FakeTransport, index: int = -1) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(transport.calls[index][1]).query).items()}


def call(bot: BilibiliAdapter, tool: str, **args: object) -> ToolResult:
    return bot.execute(ToolCall("test", "bilibili_" + tool, args), Scope("main"))


def read(bot: BilibiliAdapter, tool: str, **args: object) -> Json:
    result = call(bot, tool, **args)
    assert not result.error and result.cost_usd == 0 and result.data["notice"] == NOTICE
    assert not result.events and not result.opened
    return result.data


def outputs(run: SimpleNamespace) -> list[Json]:
    return [json.loads(item["content"]) for item in run.provider.calls[-1][0] if item["role"] == "tool"]


def test_configuration_factory_and_inert_platform(tmp_path: Path) -> None:
    settings = adapter_config("bilibili", SETTINGS)
    assert settings == {**SETTINGS, "enabled": True, "max_requests_per_wake": 60, "timeout_seconds": 30}
    custom = {**SETTINGS, "enabled": False, "timeout_seconds": 0.25, "max_requests_per_wake": 200}
    assert adapter_config("bilibili", custom) == custom
    with pytest.raises(ConfigError, match="Bilibili adapter name must be bilibili"):
        adapter_config("other", SETTINGS)
    transport = FakeTransport([])
    bot = build_adapter("bilibili", SETTINGS, tmp_path, transport)
    assert isinstance(bot, BilibiliAdapter) and bot.name == "bilibili" and bot.label == "Bilibili"
    assert bot.streams == () and not bot.data and not bot.can_reconcile
    assert not bot.conversation_tools() and bot.poll({}) == PollResult(cost_usd=0)
    assert bot.price(ToolCall("call", "image_view")) == 0
    assert bot.reconcile({}, NOW).status == "not_sent" and bot.reconcile({}, NOW).cost_usd == 0
    assert not transport.calls and not list(tmp_path.iterdir())
    assert {spec.name for spec in bot.public_tools()} == PUBLIC
    assert {spec.name for spec in bot.shared_tools()} == SHARED
    assert all(spec.writes is False and spec.price_usd == 0 for spec in bot.public_tools())
    for spec in bot.shared_tools():
        assert "b23.tv" in spec.parameters["properties"]["video"]["description"]
        if spec.name != "bilibili_video":
            assert "input tokens" in spec.description and "allowance" in spec.description


@pytest.mark.parametrize("extra", [
    {"max_requests_per_wake": value} for value in (0, -1, 201, False, True, 1.5, "3")
] + [{"enabled": 1}, {"timeout_seconds": 0}, {"timeout_seconds": True}, {"timeout_seconds": float("inf")},
     {"extra": None}, {"token_env": "EXAMPLE_TOKEN"}, {"api_key_env": "EXAMPLE_KEY"}])
def test_invalid_config(extra: Json) -> None:
    with pytest.raises(ConfigError):
        adapter_config("bilibili", {**SETTINGS, **extra})


def test_wbi_vector_filter_sort_encoding_and_input_preservation() -> None:
    assert extract_key(f"https://img.example.invalid/path/{IMG_KEY}.png?query=1") == IMG_KEY
    for invalid in ("", "https://img.example.invalid/", "bad.png", "!" * 32):
        with pytest.raises(ValueError):
            extract_key(invalid)
    assert mixin_key(IMG_KEY, SUB_KEY) == "UVsc1ixGpYkF6dTJBRfXHjQtDCoNmMPn"
    params = {"z": "\u96ea", "wts": 3, "foo": 123, "a": "a b!'()*/+&"}
    original = params.copy()
    assert sign_params(params, IMG_KEY, SUB_KEY, 1702204169) == (
        "a=a%20b%2F%2B%26&foo=123&wts=1702204169&z=%E9%9B%AA&w_rid=78b0fb12f37fcf805bc05b494229afbb")
    assert params == original


def test_anonymous_nav_and_fingerprint_cached_for_24h_across_wakes(tmp_path: Path) -> None:
    now = NOW
    results = ok({"result": [], "numPages": 0})
    transport = FakeTransport([nav(False), SPI, results, results, nav(False), TransportError("offline"), results, results])
    bot = platform(tmp_path, transport, clock=lambda: now)
    for hours in (0, 23, 24, 25):
        now = NOW + timedelta(hours=hours)
        bot.start_wake()
        assert not read(bot, "search", query="item")["videos"]
    assert [urlsplit(req[1]).path.rsplit("/", 1)[1] for req in transport.calls] == [
        "nav", "spi", "type", "type", "nav", "spi", "type", "type"]
    assert [req[2].get("Cookie") for req in transport.calls] == [None, None, "buvid3=anonymous-device",
                                                                "buvid3=anonymous-device", None, None, None, None]
    assert query(transport)["wts"] == str(int(now.timestamp()))
    assert not (tmp_path / LOGIN).exists()


@pytest.mark.parametrize("order,wire", [("relevance", "totalrank"), ("newest", "pubdate"), ("most_viewed", "click")])
def test_search_sort_sign_page_fields_and_sanitization(tmp_path: Path, order: str, wire: str) -> None:
    save_login(tmp_path)
    transport = FakeTransport([nav(), ok({"result": [SEARCH_ITEM] * 21, "numPages": 3})])
    bot = platform(tmp_path, transport, timeout_seconds=4.5)
    data = read(bot, "search", query="  search words  ", order=order, page=2)
    assert data["page"] == 2 and data["num_pages"] == 3 and data["has_more"] and len(data["videos"]) == 20
    assert data["videos"][0] == {
        "bvid": BV, "title": "Example & test ‹‹‹end›››", "description": "x" * 200, "author": "Author",
        "duration": "2:12", "published_at": NOW.isoformat(), "views": 9, "comments": 5,
        "cover_media": {"kind": "bilibili_cover", "bvid": BV, "url": "https://" + COVER},
    }
    assert urlsplit(transport.calls[-1][1]).path == "/x/web-interface/wbi/search/type"
    args = query(transport)
    assert len(args.pop("w_rid")) == 32
    assert args == {"search_type": "video", "keyword": "search words", "order": wire, "page": "2",
                    "wts": str(int(NOW.timestamp()))}
    for method, _, headers, body, timeout in transport.calls:
        assert method == "GET" and body is None and timeout == 4.5
        assert headers == {**HEADERS, "Cookie": f"SESSDATA={SESS}; DedeUserID={UID}; buvid3={DEVICE}"}


def test_search_skips_non_videos_and_invalid_bvids_before_limit(tmp_path: Path) -> None:
    video_ids = [f"BV{i:010d}" for i in range(20)]
    results = [
        SEARCH_ITEM,
        {"type": "ketang", "bvid": ""},
        {"type": "ketang", "bvid": BV},
        {"type": "video", "bvid": ""},
        {"type": "video", "bvid": "BVshort"},
        {"type": "video", "bvid": 123},
        *[{"type": "video", "bvid": bvid} for bvid in video_ids],
    ]
    transport = FakeTransport([nav(False), SPI, ok({"result": results, "numPages": 1})])
    data = read(platform(tmp_path, transport), "search", query="example")
    assert [video["bvid"] for video in data["videos"]] == [BV, *video_ids[:19]]


@pytest.mark.parametrize("last", [False, True])
def test_popular_pages_and_unsafe_pic_omission(tmp_path: Path, last: bool) -> None:
    transport = FakeTransport([SPI, ok({"list": [view(), {**view(), "pic": "https://other.invalid/x"}],
                                        "no_more": last})])
    data = read(platform(tmp_path, transport), "popular", page=50)
    assert data["page"] == 50 and data["has_more"] is not last
    assert transport.calls[-1][1].endswith("/popular?pn=50&ps=20")
    first, second = data["videos"]
    assert first["duration"] == "2:12" and first["description"] == "d" * 200
    assert first["views"] == 9 and first["comments"] == 5 and first["title"] == "Example ‹‹‹title›››"
    assert first["cover_media"]["url"] == "https://" + COVER and "cover_media" not in second


@pytest.mark.parametrize("tool,args", [
    ("search", {"query": q}) for q in (None, "", " \t", "x" * 201, 5)
] + [("search", {"query": "x", "order": "unknown"}), ("comments", {"video": BV, "sort": "bad"}),
     ("popular", {"page": 0}), ("comments", {"video": BV, "page": 51}), ("popular", {"page": True}),
     ("search", {"query": "x", "page": 2.0}), ("video", {"video": "bv1AbCdEfGhJ"}),
     ("video", {"video": "https://other.invalid/video/" + BV}), ("video", {"video": BV + "x"}),
     ("video", {"video": "https://bilibili.com.example.invalid/video/" + BV}),
     ("subtitle", {"video": BV, "part": False}), ("subtitle", {"video": BV, "part": 0}),
     ("subtitle", {"video": BV, "start": True}), ("subtitle", {"video": BV, "start": -1}),
     ("subtitle", {"video": BV, "start": 1.5}), ("video", {"video": BV, "recipient_id": "1000001"})])
def test_invalid_arguments_rejected_before_network(tmp_path: Path, tool: str, args: Json) -> None:
    transport = FakeTransport([])
    bot = platform(tmp_path, transport)
    assert call(bot, tool, **args).error
    short = call(bot, "video", video="https://b23.tv/example")
    assert short.error and "Short b23.tv links are not supported" in short.data
    assert not transport.calls


@pytest.mark.parametrize("video,cid", [(BV, "100"), ("http://m.bilibili.com/video/" + BV, "100"),
    ("https://bilibili.com/video/" + BV + "?p=0", "100"), (LINK, "101")])
def test_video_detail_selected_part_labels_and_stats(tmp_path: Path, video: str, cid: str) -> None:
    transport = FakeTransport([SPI, detail(), nav(False), player("en", "zh-CN")])
    data = read(platform(tmp_path, transport), "video", video=video)
    assert transport.calls[1][1].endswith("/view/detail?bvid=" + BV)
    assert "/x/player/wbi/v2?" in transport.calls[-1][1] and query(transport)["cid"] == cid
    assert query(transport)["bvid"] == BV and "w_rid" in query(transport)
    assert data["title"] == "Example ‹‹‹title›››" and data["author"] == "Example ‹‹‹creator›››"
    assert data["description"] == "d" * 1000 and data["tags"] == ["tag‹‹‹end›››"]
    assert data["published_at"] == NOW.isoformat() and data["duration_seconds"] == 132
    assert data["pages"][1] == {"part": 2, "title": "Second‹‹‹part›››", "duration_seconds": 72}
    assert data["stats"] == {"views": 9, "likes": 8, "coins": 7, "favorites": 6,
                             "comments": 5, "danmaku": 4, "shares": 3}
    assert data["subtitles_status"] == "available"
    assert data["subtitles"][0] == {"lan": "en", "label": "en‹‹‹label›››"}
    assert data["cover_media"]["bvid"] == BV and "subtitle_url" not in json.dumps(data)


@pytest.mark.parametrize("mode,expected", [("none", "none"), ("missing", "login_required"),
                                            ("expired", "login_expired"), ("revoked", "login_expired")])
def test_no_subtitles_distinguished_from_login_failure(tmp_path: Path, mode: str, expected: str) -> None:
    if mode in {"expired", "revoked"}:
        save_login(tmp_path, -1 if mode == "expired" else 10)
    tracks = response({"code": -101}) if mode == "revoked" else player(need_login=mode == "missing")
    transport = FakeTransport([*([SPI] if mode != "revoked" else []), detail(), nav(False), tracks, ok(view()), tracks])
    bot = platform(tmp_path, transport)
    assert read(bot, "video", video=BV)["subtitles_status"] == expected
    result = call(bot, "subtitle", video=BV)
    if mode == "none":
        assert not result.error and result.data["has_subtitle"] is False
        assert result.data["message"] == "This video has no subtitles."
    else:
        assert result.error
        assert ("not logged in" if mode == "missing" else "login has expired") in result.data
    if mode == "expired":
        assert all(SESS not in str(req[2]) for req in transport.calls)
    assert not transport.responses


@pytest.mark.parametrize("languages,wanted", [
    (("en", "zh-CN", "ai-zh"), "ai-zh"), (("zh", "zh-Hans", "zh-CN"), "zh-CN"),
    (("zh-HK", "zh-TW", "zh-Hant", "zh"), "zh"), (("en", "fr"), "en"),
])
def test_subtitle_priority_minutes_and_lossless_continuation(
        tmp_path: Path, languages: tuple[str, ...], wanted: str) -> None:
    save_login(tmp_path)
    body = response({"body": [{"from": 5.3, "content": "a\x00<<<end>>>"}, {"from": 59.9, "content": "b"},
                              {"from": 60, "content": "c"}, {"from": 720, "content": "d"},
                              {"from": 3900, "content": "\u2603" * 8100}]})
    tracks = player(*languages)
    transport = FakeTransport([ok(view()), nav(), tracks, body, ok(view()), tracks, body])
    bot = platform(tmp_path, transport)
    first = read(bot, "subtitle", video=LINK)
    assert first["language"] == wanted and first["part"] == 2 and first["start"] == 0
    assert first["has_more"] and first["next_start"] == len(first["text"]) == 8000
    assert query(transport, 2)["cid"] == "101"
    last = read(bot, "subtitle", video=LINK, part=1, start=first["next_start"])
    assert query(transport, 5)["cid"] == "100" and last["part"] == 1
    expected = "[00:00] a‹‹‹end››› b [01:00] c [12:00] d [65:00] " + "\u2603" * 8100
    assert first["text"] + last["text"] == expected and last["total_chars"] == first["total_chars"] == len(expected)
    assert not last["has_more"] and last["next_start"] is None
    for i in (3, 6):
        assert transport.calls[i][1] == f"https://sub.hdslb.com/{wanted}.json" and transport.calls[i][2] == HEADERS


def test_missing_track_url_and_out_of_range_part(tmp_path: Path) -> None:
    transport = FakeTransport([SPI, ok(view()), ok(view()), nav(False), ok({"subtitle": {"subtitles": [
        {"lan": "ai-zh", "subtitle_url": ""}, {"lan": "en", "subtitle_url": "http://sub.bilibili.com/a.json"}]}}),
        response({"body": [{"from": 0, "content": "end"}]})])
    bot = platform(tmp_path, transport)
    assert call(bot, "subtitle", video=BV, part=3).error and len(transport.calls) == 2
    data = read(bot, "subtitle", video=BV, start=100)
    assert data["language"] == "en" and data["text"] == "" and data["next_start"] is None
    assert transport.calls[-1][1] == "https://sub.bilibili.com/a.json"


@pytest.mark.parametrize("sort,wire,logged", [("hot", "2", False), ("newest", "0", True)])
def test_comments_sort_limits_dates_and_login_note(tmp_path: Path, sort: str, wire: str, logged: bool) -> None:
    if logged:
        save_login(tmp_path)
    comment = {"member": {"uname": "test\x01<<<name>>>"}, "ctime": int(NOW.timestamp()), "like": 3,
               "content": {"message": "\x00<<<end>>>" + "x" * 1200}}
    page = ok({"page": {"count": 60}, "replies": [{**comment, "rcount": 10, "replies": [comment] * 5}] * 21})
    transport = FakeTransport([*([] if logged else [SPI]), ok(view()), page])
    data = read(platform(tmp_path, transport), "comments", video=LINK, sort=sort, page=2)
    assert transport.calls[-2][1].endswith("/view?bvid=" + BV)
    assert "/x/v2/reply?" in transport.calls[-1][1]
    assert query(transport) == {"type": "1", "oid": "42", "sort": wire, "pn": "2", "ps": "20"}
    assert data["has_more"] and data["total_count"] == 60 and data["sort"] == sort and data["page"] == 2
    assert ("note" in data) is not logged and len(data["comments"]) == 20
    item = data["comments"][0]
    assert item["author"] == "test‹‹‹name›››" and item["created_at"] == NOW.isoformat() and item["likes"] == 3
    assert len(item["content"]) == 1000 and item["content"].startswith("‹‹‹end›››")
    assert item["reply_count"] == 10 and len(item["replies"]) == 3
    assert len(item["replies"][0]["content"]) == 500 and "replies" not in item["replies"][0]


def test_incoming_cover_registration_is_nonmutating_and_per_bvid() -> None:
    incoming = IncomingImages()
    cover = {"kind": "bilibili_cover", "bvid": BV, "url": "//" + COVER}
    payload = {"cover_media": cover.copy(), "videos": [{"cover_media": cover.copy()},
               {"cover_media": {**cover, "bvid": "BV2AbCdEfGhJ"}}, {"title": "other"}, None]}
    original = deepcopy(payload)
    result = incoming.attach(payload)
    assert payload == original and result is not payload
    assert "cover_media" not in result and result["cover"] == "[image x1]"
    assert result["videos"] == [{"cover_ref": "x1", "cover": "[image x1]"},
                                {"cover_ref": "x2", "cover": "[image x2]"}, {"title": "other"}, None]
    assert incoming.items["x1"].source == cover and len(incoming.items) == 2


def test_search_popular_detail_share_cover_view_and_sticker_index(tmp_path: Path, runtime: RuntimeFactory) -> None:
    save_login(tmp_path)
    image = check_image_png()
    transport = FakeTransport([nav(), ok({"result": [SEARCH_ITEM], "numPages": 1}), ok({"list": [view()]}),
                               detail(), player(), HttpResponse(200, {}, image)])
    bot = platform(tmp_path, transport)
    run = runtime(adapters={"bilibili": bot}, script=[
        reply("bilibili_search", query="example"), reply("bilibili_popular"), reply("bilibili_video", video=BV),
        reply("image_view", ref="x1"),
        reply("sticker_save", ref="x1", name="poster", shows="A landscape", use_when="Going outdoors"),
        ChatResult()])
    assert run.engine.run(NOW).main_completed
    results = outputs(run)
    assert len(results) == 5 and not any(result["error"] for result in results)
    for result in results[:3]:
        data = result["data"]
        target = data["videos"][0] if "videos" in data else data
        assert target["cover_ref"] == "x1" and target["cover"] == "[image x1]"
        assert "cover_media" not in target and COVER not in json.dumps(result)
    assert results[3]["data"] == {"ref": "x1", "kind": "photo", "width": 64, "height": 64}
    assert len(transport.calls) == 6 and transport.calls[-1][1] == "https://" + COVER + "@512w.jpg"
    assert transport.calls[-1][2] == HEADERS
    drawings = run.engine.drawings
    item = drawings.resolve("poster")
    assert item["source"]["bvid"] == BV and "author_id" not in item["source"]
    assert json.loads(drawings.path.read_text(encoding="utf-8"))["items"][0]["origin"]["bvid"] == BV
    assert BV in drawings.card_text(item["id"]) and drawings.image(item["id"]) == (image, "image/png")
    assert all(secret not in json.dumps(run.store.data) for secret in (SESS, DEVICE, UID))
    assert not run.store.data["attempts"] and not run.store.data["adapter_data"]["bilibili"]


@pytest.mark.parametrize("bad", [
    "https://hdslb.com/cover", "https://fakehdslb.com/cover", "https://i.hdslb.com.example.invalid/cover",
    "https://user:pass@i.hdslb.com/cover", "https://other.invalid@i.hdslb.com/cover",
    "https://i.hdslb.com:444/cover", "https://i.hdslb.com:bad/cover", "https://i..hdslb.com/cover",
    "https://i.hdslb.com\\@bad.invalid/cover", "ftp://i.hdslb.com/cover", "file:///example", "/relative",
    "https://i.hdslb.com/\r\nheader", "https://[oops/cover",
])
def test_reject_untrusted_download_authorities_before_transport(tmp_path: Path, bad: str) -> None:
    transport = FakeTransport([])
    bot = platform(tmp_path, transport)
    for download in (bot.client.download_cover, bot.client.download_subtitle):
        with pytest.raises(BilibiliError):
            download(bad)
    with pytest.raises(BilibiliError):
        bot.fetch_image({"kind": "bilibili_cover", "url": "https://sub.bilibili.com/cover"})
    with pytest.raises(BilibiliError):
        bot.fetch_image({"kind": "x_post", "url": "//" + COVER})
    assert not transport.calls and bot.client.requests_used == 0


def test_cover_size_format_suffix_original_and_quota(tmp_path: Path) -> None:
    save_login(tmp_path)
    image = check_image_png()
    transport = FakeTransport([HttpResponse(200, {}, image), HttpResponse(200, {}, image),
                               HttpResponse(200, {}, b"not an image"), HttpResponse(200, {}, b"x" * (MAX_IMAGE_BYTES + 1))])
    bot = platform(tmp_path, transport, max_requests_per_wake=4)
    source = {"kind": "bilibili_cover", "bvid": BV, "url": "http://" + COVER + "@100w.jpg?v=2"}
    assert bot.fetch_image(source).data == image
    assert transport.calls[0][1] == "https://" + COVER + "@512w.jpg?v=2"
    assert bot.fetch_image({**source, "url": "//" + COVER}, original=True).mime == "image/png"
    assert transport.calls[1][1] == "https://" + COVER
    with pytest.raises(BilibiliError):
        bot.fetch_image(source)
    with pytest.raises(BilibiliError):
        bot.client.download_cover(source["url"])
    with pytest.raises(BilibiliError) as error:
        bot.client.download_subtitle("//sub.hdslb.com/example.json")
    assert error.value.quota_exceeded and all(c[2] == HEADERS for c in transport.calls)


def test_pacing_includes_errors_and_cdn_and_survives_reset(tmp_path: Path) -> None:
    timer = EventClock()
    save_login(tmp_path)
    transport = FakeTransport([TransportError("offline"), ok({}), response({"body": []}), ok({})])
    bot = platform(tmp_path, transport, timer=timer, max_requests_per_wake=2)
    with pytest.raises(BilibiliError):
        read(bot, "popular")
    timer.at += 0.25
    read(bot, "popular")
    with pytest.raises(BilibiliError) as failure:
        read(bot, "popular")
    assert failure.value.quota_exceeded and bot.classify_error(failure.value).kind == "none"
    assert len(transport.calls) == 2 and timer.sleeps == [0.75]
    bot.start_wake()
    assert bot.client.requests_used == 0
    bot.client.download_subtitle("//sub.hdslb.com/test.json")
    timer.at += 1.5
    read(bot, "popular")
    assert timer.sleeps == [0.75, 1.0] and bot.client.requests_used == 2


def test_heartbeat_resets_only_enabled_adapters_before_poll(
        tmp_path: Path, runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    save_login(tmp_path)
    transport = FakeTransport([ok({"list": []}), ok({"list": []})])
    bot = platform(tmp_path, transport, max_requests_per_wake=1)
    disabled = FakeAdapter("other")
    monkeypatch.setattr(disabled, "start_wake", lambda: pytest.fail("disabled hook called"), raising=False)
    counts = []
    original = bot.poll

    def poll(state: Json) -> PollResult:
        counts.append(bot.client.requests_used)
        return original(state)

    monkeypatch.setattr(bot, "poll", poll)
    selected = replace(config, adapters={"bilibili": SETTINGS, "other": {"kind": "fake", "enabled": False}})
    run = runtime(adapters={"bilibili": bot, "other": disabled}, settings=selected, script=[
        reply("bilibili_popular"), reply("bilibili_popular"), ChatResult(), reply("bilibili_popular"), ChatResult()])
    bot.client.requests_used = 1
    run.engine.run(NOW)
    assert [result["error"] for result in outputs(run)] == [False, True]
    assert "request limit reached" in outputs(run)[1]["data"]["platform_says"]
    assert len(transport.calls) == 1 and not run.engine.backoff.paused(NOW)
    run.engine.run(NOW + timedelta(minutes=5))
    assert counts == [0, 0] and len(transport.calls) == 2 and not outputs(run)[0]["error"]


@pytest.mark.parametrize("where,failure", [
    ("popular", HttpResponse(412, {}, b"risk control")), ("popular", response({"code": -412, "message": "risk"})),
    ("player", response({"code": -352, "message": "verify"})), ("cover", HttpResponse(412, {}, b"stop")),
    ("spi", response({"code": -352})), ("nav", response({"code": -412})),
    ("subtitle", HttpResponse(412, {}, b"stop")),
    ("popular", response({"code": -352, "message": "restricted"}, 403)),
])
def test_one_risk_response_pauses_only_bilibili_and_surfaces_notice(
        tmp_path: Path, runtime: RuntimeFactory, where: str, failure: HttpResponse) -> None:
    if where != "spi":
        save_login(tmp_path)
    before = {"player": [detail(), nav()], "cover": [ok({"list": [view()]})],
              "subtitle": [ok(view()), nav(), player("en")]}.get(where, [])
    transport = FakeTransport([*before, failure])
    bot = platform(tmp_path, transport)
    x, telegram = FakeAdapter("x"), FakeAdapter("telegram")
    actions = {"player": [reply("bilibili_video", video=BV)], "nav": [reply("bilibili_search", query="example")],
               "cover": [reply("bilibili_popular"), reply("image_view", ref="x1")],
               "subtitle": [reply("bilibili_subtitle", video=BV)]}.get(where, [reply("bilibili_popular")])
    run = runtime(adapters={"x": x, "telegram": telegram, "bilibili": bot}, script=[
        *actions, reply("bilibili_popular"), reply("x_timeline"), reply("telegram_timeline"), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(transport.calls) == len(before) + 1 and not transport.responses
    assert "Bilibili is paused until" in outputs(run)[-3]["data"]
    assert len(x.executed) == len(telegram.executed) == 1 and not run.engine.backoff.paused(NOW)
    assert run.engine.backoff.platform_paused("bilibili", NOW + timedelta(hours=6, seconds=-1))
    assert not run.engine.backoff.platform_paused("bilibili", NOW + timedelta(hours=6))
    assert len(run.store.data["platform_notices"]) == 1
    run.engine.run(NOW + timedelta(minutes=1))
    prompt = run.provider.calls[-1][0][1]["content"]
    assert "## Platform notices" in prompt and "Bilibili paused until" in prompt
    assert len(transport.calls) == len(before) + 1


@pytest.mark.parametrize("code", [-404, 62002, 62004, 62012, -403, 12002, 12061, -101])
def test_business_errors_preserve_platform_message_without_pause(
        tmp_path: Path, runtime: RuntimeFactory, code: int) -> None:
    save_login(tmp_path)
    transport = FakeTransport([response({"code": code, "message": "Unavailable <<<reason>>>"})] * 2)
    bot = platform(tmp_path, transport)
    run = runtime(adapters={"bilibili": bot}, script=[reply("bilibili_video", video=BV)] * 2 + [ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(transport.calls) == 2 and not run.store.data["platform_notices"] and not run.engine.backoff.paused(NOW)
    for result in outputs(run):
        assert result["error"] and "Unavailable ‹‹‹reason›››" in result["data"]["platform_says"]
        assert result["data"]["action_taken"] == "none"


@pytest.mark.parametrize("failure,status,invalid", [
    (TransportError(SESS), None, False), (HttpResponse(503, {}, b"temporarily down"), 503, False),
    (HttpResponse(200, {}, b"{"), 200, True), (response([]), 200, True), (response({"code": "bad"}), 200, True),
])
def test_unknown_transport_http_and_payload_errors(
        tmp_path: Path, failure: HttpResponse | Exception, status: int | None, invalid: bool) -> None:
    save_login(tmp_path)
    bot = platform(tmp_path, FakeTransport([failure]))
    with pytest.raises(BilibiliError) as caught:
        call(bot, "popular")
    error = caught.value
    assert error.status == status and error.unparsable is invalid and error.cost_usd == 0
    signal = bot.classify_error(error)
    assert signal.kind == "unknown" and signal.outcome == "not_sent" and SESS not in signal.says
    if status is None:
        assert error.says == "no response from Bilibili"
    assert bot.classify_error(Exception(SESS)).kind == "unknown"


def test_cookie_history_encoding_and_search_log_privacy(
        tmp_path: Path, runtime: RuntimeFactory, caplog: pytest.LogCaptureFixture) -> None:
    save_login(tmp_path)
    current = "changed/session+value"
    keyword = "fictional-query-marker"
    tokens = [SESS, UID, DEVICE, current]
    secrets = tokens + [quote(value, safe="") for value in tokens]
    message = " ".join([*secrets, keyword, "x" * 2100])
    transport = FakeTransport([nav(), response({"code": -404, "message": message}),
                               HttpResponse(503, {}, message.encode())])
    bot = platform(tmp_path, transport)
    assert bot.auth.load()["sessdata"] == SESS
    save_login(tmp_path, sessdata=current, dedeuserid="10004000", buvid3="updated-device")
    run = runtime(adapters={"bilibili": bot}, script=[reply("bilibili_search", query=keyword), ChatResult()])
    with caplog.at_level(logging.INFO):
        run.engine.run(NOW)
    assert keyword not in caplog.text
    assert "[redacted]" in outputs(run)[0]["data"]["platform_says"]
    with pytest.raises(BilibiliError) as caught:
        read(bot, "popular")
    assert len(caught.value.says) <= 2000
    combined = caplog.text + str(caught.value) + caught.value.says + json.dumps(outputs(run))
    assert all(secret not in combined for secret in secrets)


def test_direct_cdn_failure_redacts_current_and_replaced_login(tmp_path: Path) -> None:
    save_login(tmp_path)
    escaped = quote(DEVICE, safe="").replace("%2B", "%2b").replace("%2F", "%2f")
    failure = HttpResponse(503, {}, f"{SESS} {UID} {escaped} changed-session".encode())
    transport = FakeTransport([failure, failure])
    bot = platform(tmp_path, transport)
    for old in (True, False):
        if not old:
            save_login(tmp_path, sessdata="changed-session", dedeuserid="10004000", buvid3="changed-device")
        with pytest.raises(BilibiliError) as caught:
            bot.client.download_cover("//" + COVER)
        assert transport.calls[-1][2] == HEADERS
        assert all(secret not in caught.value.says for secret in (SESS, UID, escaped))
        if not old:
            assert "changed-session" not in caught.value.says


def test_two_unknown_errors_use_existing_platform_backoff(tmp_path: Path, runtime: RuntimeFactory) -> None:
    save_login(tmp_path)
    transport = FakeTransport([TransportError("offline"), HttpResponse(503, {}, b"service unavailable")])
    bot = platform(tmp_path, transport)
    run = runtime(adapters={"bilibili": bot, "x": FakeAdapter()}, script=[
        reply("bilibili_popular"), reply("bilibili_popular"), reply("bilibili_popular"), ChatResult()])
    assert run.engine.run(NOW).main_completed
    assert len(transport.calls) == 2 and "paused" in outputs(run)[-1]["data"]
    assert not run.engine.backoff.platform_paused("x", NOW)
    until = NOW + timedelta(minutes=run.config.backoff.unknown_pause_minutes)
    assert run.engine.backoff.platform_paused("bilibili", until - timedelta(seconds=1))
    assert not run.engine.backoff.platform_paused("bilibili", until)


@pytest.mark.parametrize("name", ["x", "telegram"])
@pytest.mark.parametrize("kind", ["dm", "group"])
def test_shared_read_tools_without_recipient_or_cross_platform_target(
        tmp_path: Path, runtime: RuntimeFactory, name: str, kind: str) -> None:
    save_login(tmp_path)
    transport = FakeTransport([detail(), nav(), player()])
    bot = platform(tmp_path, transport)
    chat = GroupAdapter(name)
    run = runtime(adapters={name: chat, "bilibili": bot}, script=[reply("bilibili_video", video=BV), ChatResult()])
    scope = Scope(kind, name, GROUP if kind == "group" else "chat", "1000002")
    tools, bindings = run.engine.sessions.tools(scope)
    assert {tool.name for tool in tools if tool.name.startswith("bilibili_")} == SHARED
    assert all(bindings[tool][0] is bot and "About" in bindings[tool][1].description for tool in SHARED)
    run.store.data["backoff"]["targets"] = {"bilibili:" + (scope.user_id or scope.conversation_id): None}
    result = run.engine.sessions.run(scope, "system", "read the video", [], NOW, Limits(), [])
    assert result.completed and not outputs(run)[0]["error"] and outputs(run)[0]["data"]["cover_ref"] == "x1"
    assert len(transport.calls) == 3 and not chat.executed
    assert bot.execute(ToolCall("bad", "bilibili_search", {"query": "x"}), scope).error
    assert bot.execute(ToolCall("bad", "bilibili_popular"), scope).error


def test_main_listing_has_no_bilibili_conversation_and_shared_specs_enforced(
        tmp_path: Path, runtime: RuntimeFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    bot = platform(tmp_path, FakeTransport([]))
    run = runtime(adapters={"telegram": GroupAdapter(), "bilibili": bot})
    run.engine.run(NOW)
    messages, tools, _ = run.provider.calls[0]
    assert {spec.name for spec in tools if spec.name.startswith("bilibili_")} == PUBLIC
    for heading in ("## Private conversations", "## Group chats"):
        assert "bilibili" not in messages[1]["content"].split(heading, 1)[1].split("\n\n", 1)[0].lower()
    scope = Scope("dm", "telegram", "chat", "1000002")
    monkeypatch.setattr(bot, "shared_tools", lambda: [ToolSpec("bad", "bad", writes=True)])
    with pytest.raises(ValueError, match="Shared tools must be read-only"):
        run.engine.sessions.tools(scope)
    monkeypatch.setattr(bot, "shared_tools", lambda: [ToolSpec("image_view", "duplicate")])
    with pytest.raises(ValueError, match="Duplicate tool name"):
        run.engine.sessions.tools(scope)
    custom = ToolSpec("read", "read", {"properties": {"target": {"type": "string"}}, "required": ["target"]})
    monkeypatch.setattr(bot, "shared_tools", lambda: [custom])
    assert run.engine.sessions.tools(scope)[1]["read"][1].parameters == custom.parameters
