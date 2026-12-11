"""sticker cards, transient incoming media and offline dream integration."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from types import SimpleNamespace
import tomllib
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes.dream import ROOT_URI, add_material, build_dream, habit
from tests.fakes.images import FakeImageProvider, KEY, settings as image_settings
from tests.fakes.openviking import OpenVikingTransport
from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from tests.test_config import sample, save
from tests.test_x_chat import CONVERSATION, PNG, encrypted, message, platform, public
from tests.test_sessions import reply
from vessel import __version__
from vessel.adapters.x.adapter import MAX_IMAGE_BYTES, XAdapter
from vessel.adapters.x.chat_crypto import XdkChatCrypto
import vessel.adapters.x.chat_crypto as crypto_module
from vessel.adapters.x.errors import XError
from vessel.adapters.x.prices import DEFAULT_PRICES
from vessel.config import InstanceConfig, load_config
from vessel.core.drawings import DrawingStore, drawing_name
from vessel.core.dream import DEFAULT_RECALL, DreamMaterial, read_recall, valid_recall
from vessel.core.heartbeat import event_data
from vessel.core.history import recent_history
from vessel.core.messages import content_text, retire_images
from vessel.core.intuition import Intuition
from vessel.core.prompt import user_prompt
from vessel.core.session import Limits
from vessel.core.state import write_json
from vessel.http import HttpResponse, TransportError
from vessel.memory.openviking import OpenVikingClient
from vessel.memory.ov_sessions import capture_messages, event_message
from vessel.types import ChatResult, FetchedImage, ImageData, Json, Scope, ToolCall, ToolResult

OV = {"url": "https://ov.example.invalid", "root_uri": ROOT_URI}
POST_SOURCE = {"kind": "x_post", "post_id": "2000001", "media_key": "fake-media"}
URL = "https://pbs.twimg.com/media/fictional.jpg"


@pytest.fixture
def stickers(runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images={"models": {"imagine": image_settings()}, "references": {}}))
    run.engine.drawings.clock = lambda: NOW
    run.engine.sessions.image_providers = {"imagine": FakeImageProvider()}
    return run


def core(run: SimpleNamespace, tool: str, /, **args: object) -> ToolResult:
    return run.engine.sessions._core(ToolCall("tool", tool, args), Scope("main"), [], NOW)


def named(store: DrawingStore, name: str = "wave") -> Json:
    item = store.add(PNG, "image/png", {})
    return store.rename(item["id"], name, "A cat waves", "Greeting someone")


def lookup(kind: str = "photo", url: str = URL, **changes: object) -> HttpResponse:
    return response({"data": {"id": "2000001"}, "includes": {"media": [{"media_key": "fake-media", "type": kind,
        "url": url, "preview_image_url": url, "width": 1, "height": 1, **changes}]}})


def connect(run: SimpleNamespace, x: XAdapter) -> None:
    run.engine.adapters["x"] = x
    x.media_source = run.engine.drawings.image
    x.media_checkpoint = run.store.save
    run.engine.sessions.prepare_events([])
    run.engine.sessions.incoming.register(POST_SOURCE)


@pytest.mark.parametrize("source,expected", [
    ({"kind": "drawn"}, "drawn by me, 2026-12-04."),
    ({"kind": "x_post", "post_id": "2000001", "date": "2026-12-04"}, "saved from https://x.com/i/status/2000001, 2026-12-04."),
    ({"kind": "x_chat", "author_id": "1000003", "date": "2026-12-04"}, "saved from a private message from x:1000003, 2026-12-04."),
])
def test_card_format_source_newlines_and_recent_notes(tmp_path: Path, source: Json, expected: str) -> None:
    store = DrawingStore(tmp_path, clock=lambda: NOW)
    item = (store.add(PNG, "image/png", {}) if source["kind"] == "drawn" else store.collect(PNG, "image/png", source))
    identity = item["id"]
    store.rename(identity, "wave", " A cat\nwaves ", " To greet\nsomeone ")
    assert store.card_path(identity).read_text(encoding="utf-8") == (
        f"# wave ({identity})\nShows: A cat waves\nUse when: To greet someone\nSource: {expected}\nNotes:\n")
    assert [item["id"] for item in store.pending_cards()] == [identity]
    for number in range(7):
        store.add_note(identity, "2026-12-04", f"note {number}\ncontinued")
    card = store.resolve(identity)["card"]
    assert [note["text"] for note in card["notes"]] == [f"note {number} continued" for number in range(2, 7)]
    assert store.card_text(identity).count("\n- ") == 5
    assert DrawingStore(tmp_path).resolve(identity)["card"] == card


def test_drawn_source_date_uses_instance_timezone(stickers: SimpleNamespace) -> None:
    store = stickers.engine.drawings
    at = NOW.replace(hour=23)
    store.clock = lambda: at
    item = named(store)
    day = at.astimezone(stickers.config.zone).date().isoformat()
    assert f"Source: drawn by me, {day}." in store.card_text(item["id"])


@pytest.mark.parametrize("failure", ["http", "unconfirmed"])
def test_card_upload_retry_is_durable_and_indexed(runtime: RuntimeFactory, failure: str,
                                                 caplog: pytest.LogCaptureFixture) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV, "fictional-key", server)
    run = runtime(backend=client)
    named(run.engine.drawings)
    if failure == "http":
        server.failures[("POST", "content/write")] = 1
    else:
        server.writes_stick = False
    with caplog.at_level("INFO"):
        run.engine.synchronize(NOW)
    assert "action=card_upload_failed id=d0001" in caplog.text
    run.engine.drawings = DrawingStore(run.data_dir)
    assert run.engine.drawings.pending_cards()
    server.writes_stick = True
    run.engine.synchronize(NOW)
    assert not run.engine.drawings.pending_cards()
    uri = ROOT_URI + "media/cards/d0001.md"
    assert server.files[uri] == run.engine.drawings.card_text("d0001")
    writes = [json.loads(call[3]) for call in server.calls if call[0] == "POST" and call[1].endswith("content/write")]
    assert all("defer_processing" not in item for item in writes if item["uri"] == uri)


def test_local_cards_stay_local_and_name_move_deletion_retries(stickers: SimpleNamespace,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    run = stickers
    first = named(run.engine.drawings)
    run.engine.synchronize(NOW)
    assert run.engine.drawings.pending_cards() and not run.backend.writes
    server = OpenVikingTransport()
    run.engine.image_client = OpenVikingClient(OV, "fictional-key", server)
    run.engine.synchronize(NOW)
    collected = run.engine.drawings.collect(PNG, "image/png", {"kind": "x_post", "post_id": "2000001"})
    run.engine.drawings.rename(collected["id"], "wave", "A wave", "Greeting")
    assert run.engine.drawings.resolve(first["id"]).get("card") is None
    assert not run.engine.drawings.card_path(first["id"]).exists()
    assert run.engine.drawings.pending_card_deletions() == ["d0001"]
    server.failures[("DELETE", "fs")] = 1
    with caplog.at_level("INFO"):
        run.engine.synchronize(NOW)
    assert "action=card_delete_failed id=d0001" in caplog.text
    assert run.engine.drawings.pending_card_deletions()
    run.engine.drawings = DrawingStore(run.data_dir)
    run.engine.synchronize(NOW)
    assert not run.engine.drawings.pending_card_deletions()
    assert ROOT_URI + "media/cards/d0001.md" not in server.files
    assert ROOT_URI + "media/cards/c0001.md" in server.files


@pytest.mark.parametrize("fields", [{}, {"shows": "cat"}, {"use_when": "greet"},
    {"shows": " ", "use_when": "greet"}, {"shows": "a" * 301, "use_when": "greet"},
    {"shows": "cat", "use_when": "a" * 301}, {"shows": True, "use_when": "greet"}])
def test_first_name_requires_both_valid_fields(stickers: SimpleNamespace, fields: Json) -> None:
    item = stickers.engine.drawings.add(PNG, "image/png", {})
    with pytest.raises(ValueError):
        core(stickers, "drawing_name", id=item["id"], name="wave", **fields)
    assert not stickers.engine.drawings.named()


def test_name_boundaries_rename_and_dry_run(stickers: SimpleNamespace, runtime: RuntimeFactory) -> None:
    run = stickers
    item = run.engine.drawings.add(PNG, "image/png", {})
    core(run, "drawing_name", id=item["id"], name="wave", shows=" a ", use_when=" " + "b" * 300 + " ")
    card = run.engine.drawings.resolve("wave")["card"]
    core(run, "drawing_name", id=item["id"], name="hello")
    assert run.engine.drawings.resolve("hello")["card"] == card
    before = run.engine.drawings.path.read_bytes()
    card_before = run.engine.drawings.card_path(item["id"]).read_bytes()
    dry = runtime(settings=run.config, dry_run=True, data_dir=run.data_dir)
    assert core(dry, "drawing_name", id=item["id"], name="other").data["dry_run"]
    assert before == run.engine.drawings.path.read_bytes()
    assert card_before == run.engine.drawings.card_path(item["id"]).read_bytes()


def test_draw_ignores_removed_name_and_list_mixes_ten_recent(stickers: SimpleNamespace) -> None:
    run = stickers
    spec = {tool.name: tool for tool in run.engine.sessions.tools(Scope("main"))[0]}
    assert "name" not in spec["draw"].parameters["properties"]
    assert not core(run, "draw", prompt="cat", model="imagine", name="wave").error
    assert run.engine.drawings.resolve("d0001")["name"] is None
    for number in range(11):
        run.engine.drawings.clock = lambda number=number: NOW + timedelta(seconds=number + 1)
        if number % 2:
            run.engine.drawings.add(PNG, "image/png", {})
        else:
            run.engine.drawings.collect(PNG, "image/png", {"kind": "x_post", "post_id": "2000001"})
    run.engine.drawings.rename("c0001", "wave", "cat", "greet")
    run.engine.drawings.add(PNG, "image/png", {"name": "legacy"})
    result = core(run, "drawing_list").data
    assert len(result["recent"]) == 10 and {item["id"][0] for item in result["recent"]} == {"d", "c"}
    assert result["named_count"] == 2 and "sticker_search" in result["message"]
    assert result["missing_cards"][0]["name"] == "legacy" and "drawing_name" in result["missing_cards"][0]["message"]


def test_local_sticker_search_is_case_insensitive_sorted_and_limited(stickers: SimpleNamespace) -> None:
    for number in reversed(range(7)):
        named(stickers.engine.drawings, f"wave-{number}")
    result = core(stickers, "sticker_search", query="CAT WAVES").data
    assert [item["name"] for item in result] == [f"wave-{number}" for number in range(5)]
    assert set(result[0]) == {"id", "name", "shows", "use_when"}


def test_ov_sticker_search_uses_index_and_never_falls_back(stickers: SimpleNamespace) -> None:
    run = stickers
    item = named(run.engine.drawings)
    legacy = run.engine.drawings.add(PNG, "image/png", {"name": "legacy"})
    server = OpenVikingTransport()
    client = OpenVikingClient(OV, "fictional-key", server)
    run.memory.backend = client
    run.engine.sessions.config = replace(run.config, memory={"kind": "openviking"})
    root = ROOT_URI + "media/cards/"
    server.hits = [{"uri": root + ".overview.md"}, {"uri": root + "d9999.md"},
                   {"uri": root + legacy["id"] + ".md"}, {"uri": root + item["id"] + ".md", "abstract": "wrong"}]
    result = core(run, "sticker_search", query="cat")
    assert result.data == [{"id": item["id"], "name": "wave", "shows": "A cat waves", "use_when": "Greeting someone"}]
    assert json.loads(server.calls[-1][3]) == {"query": "cat", "target_uri": root, "limit": 5, "level": [2]}
    server.failures[("POST", "search/find")] = 1
    assert core(run, "sticker_search", query="cat").error


def test_independent_ids_shared_names_and_old_index(tmp_path: Path) -> None:
    store = DrawingStore(tmp_path, clock=lambda: NOW)
    assert named(store)["id"] == "d0001"
    assert store.collect(PNG, "image/png", {"kind": "x_post", "post_id": "2000001"})["id"] == "c0001"
    store.rename("c0001", "wave", "cat", "greet")
    assert store.resolve("wave")["id"] == "c0001" and not store.resolve("d0001")["name"]
    assert store.add(PNG, "image/png", {})["id"] == "d0002"
    assert store.collect(PNG, "image/png", {"kind": "x_post", "post_id": "2000001"})["id"] == "c0002"
    for identity in ("d0001", "c0001", "c12345"):
        with pytest.raises(ValueError):
            drawing_name(identity)
    legacy = {"next": 2, "items": [{"id": "d0001", "name": "old", "mime": "image/png", "created_at": NOW.isoformat()}]}
    write_json(store.path, legacy)
    restored = DrawingStore(tmp_path, clock=lambda: NOW)
    restored.rename("old", "wave", "cat", "greet")
    assert "Source: drawn by me, 2026-12-04." in restored.card_text("d0001")


@pytest.mark.parametrize("relation", ["quoted", "replied_to"])
def test_new_messages_precede_contexts_and_sources_are_deduplicated(tmp_path: Path, stickers: SimpleNamespace,
                                                                 relation: str) -> None:
    x = adapter(tmp_path / "auth", FakeTransport([]))
    original = post("2000002", attachments={"media_keys": ["context-media"]})
    mention = x._mention(post(attachments={"media_keys": ["fake-media"]},
        referenced_tweets=[{"type": relation, "id": "2000002"}]), [original])
    dm = replace(event("3000001", kind="dm", conversation=CONVERSATION), raw={"encoded_event": "fake-event",
        "media": [{"kind": "x_chat", "conversation_id": CONVERSATION, "event_id": "3000001", "media_hash_key": "fake-hash"}]})
    events = [event_data(mention), event_data(dm), event_data(mention)]
    prepared = stickers.engine.sessions.prepare_events(events)
    assert [item["raw"]["image_refs"] for item in prepared] == [["x1"], ["x2"], ["x1"]]
    assert prepared[0]["raw"]["context"][0]["image_refs"] == ["x3"]
    assert len(stickers.engine.sessions.incoming.items) == 3
    assert stickers.engine.sessions.incoming.register(stickers.engine.sessions.incoming.items["x2"].source) == "x2"
    assert "image_refs" not in events[0]["raw"]
    prompt = user_prompt(Scope("main"), NOW, stickers.config.zone, stickers.engine.budget.view(NOW),
                         {}, [], prepared, [], [], [], config=stickers.config)
    assert "[image x1]" in prompt and "[image x2]" in prompt and "[image x3]" in prompt
    stickers.engine.sessions.prepare_events([])
    assert core(stickers, "image_view", ref="x1").error


@pytest.mark.parametrize("tool,count", [("x_read_timeline", 5), ("x_search", 10)])
def test_read_tools_add_references_without_media_expansion(tmp_path: Path, stickers: SimpleNamespace,
                                                         tool: str, count: int) -> None:
    transport = FakeTransport([response({"data": [post(attachments={"media_keys": ["fake-media", "second-media"]})]})])
    x = adapter(tmp_path / "auth", transport)
    run = stickers
    connect(run, x)
    run.store.data["session_rounds"]["main"] = "fake-round"
    args = {"count": count, **({"query": "cat"} if tool == "x_search" else {})}
    spec = next(spec for spec in x.public_tools() if spec.name == tool)
    result = run.engine.sessions._platform(ToolCall("read", tool, args), Scope("main"), x, spec, [], NOW, Limits())
    assert result.data[0]["images"] == ["x1", "x2"]
    assert "media" not in result.data[0] and " [image x1] [image x2]" in result.data[0]["text"]
    assert len(run.engine.sessions.incoming.items) == 2
    params = parse_qs(urlsplit(transport.calls[0][1]).query)
    assert "attachments" in params["tweet.fields"][0] and "expansions" not in params


def test_history_capture_and_dream_keep_generic_placeholders(stickers: SimpleNamespace) -> None:
    run = stickers
    incoming = event_data(replace(event("3000001", kind="dm", conversation=CONVERSATION), raw={"media": [POST_SOURCE, POST_SOURCE]}))
    run.ledger.append("users/x-1000002", {"id": "fake-history", "direction": "in", "platform": "x",
        "ts": NOW.isoformat(), "payload": incoming})
    history = recent_history(run.ledger, run.memory, Scope("dm", "x", CONVERSATION, "1000002"), [], NOW, run.config)
    assert history[0].count("[image]") == 2 and "[image x" not in history[0]
    assert event_message(incoming, "dm")["parts"][0]["text"].count("[image]") == 2
    recorded = [{"role": "user", "content": [{"type": "text", "text": "[Image x1]"},
        {"type": "image", "mime": "image/png", "data": base64.b64encode(PNG).decode("ascii")}]}]
    captured = capture_messages(recorded)
    assert captured[0]["parts"][0]["text"] == "[image]"
    DreamMaterial(run.store).append(Scope("dm", "x", CONVERSATION, "1000002"), [incoming], recorded, NOW, "default", 1)
    material = DreamMaterial(run.store).read()[0]
    assert material["messages"][0].count("[image]") == 2
    assert "[image x" not in json.dumps(material) and base64.b64encode(PNG).decode("ascii") not in json.dumps(material)


def test_mixed_drawing_and_incoming_images_keep_separate_archive_labels() -> None:
    image = {"type": "image", "mime": "image/png", "data": base64.b64encode(PNG).decode("ascii")}
    content = [{"type": "text", "text": "[Drawing c0001]"}, image,
               {"type": "text", "text": "[Image x1] (preview frame of a video)"}, image,
               {"type": "text", "text": "[Image x2]"}, image]
    text = content_text(content)
    assert text.count("[image c0001]") == 1 and text.count("[image]") == 2
    messages = [{"role": "user", "content": content}]
    retire_images(messages)
    assert content_text(messages[0]["content"]) == text
    assert content_text([image, image]) == "[image]\n[image]"


@pytest.mark.parametrize("kind", ["photo", "video", "animated_gif"])
def test_post_image_view_selects_media_and_uses_small_unauthenticated_download(tmp_path: Path, kind: str) -> None:
    transport = FakeTransport([lookup(kind, preview_image_url=URL + "?token=fake"), HttpResponse(200, {}, PNG)])
    x = adapter(tmp_path, transport)
    image = x.fetch_image(POST_SOURCE, original=False)
    assert image.kind == kind and image.mime == "image/png" and image.cost_usd == 0.01
    assert (image.width, image.height) == (1, 1)
    params = parse_qs(urlsplit(transport.calls[0][1]).query)
    assert urlsplit(transport.calls[0][1]).path == "/2/tweets/2000001"
    assert params == {"expansions": ["attachments.media_keys"],
                      "media.fields": ["media_key,type,url,preview_image_url,width,height"]}
    assert transport.calls[1][2] == {} and transport.calls[1][3] is None
    query = parse_qs(urlsplit(transport.calls[1][1]).query)
    assert query["format"] == ["jpg"] and query["name"] == ["small"]
    assert ("token" in query) == (kind != "photo")
    assert image.url == (URL if kind == "photo" else URL + "?token=fake")


@pytest.mark.parametrize("url,expected", [
    ("https://pbs.twimg.com/media/fictional.png?name=orig&format=jpg&keep=yes", "png"),
    ("https://pbs.twimg.com/media/fictional?name=orig&format=webp", "webp"),
])
def test_existing_image_query_is_rewritten(tmp_path: Path, url: str, expected: str) -> None:
    transport = FakeTransport([lookup(url=url), HttpResponse(200, {}, PNG)])
    adapter(tmp_path, transport).fetch_image(POST_SOURCE, original=False)
    query = parse_qs(urlsplit(transport.calls[-1][1]).query)
    assert query["format"] == [expected] and query["name"] == ["small"]


@pytest.mark.parametrize("url", ["https://images.example.invalid/a.jpg", "http://pbs.twimg.com/a.jpg",
                                  "https://pbs.twimg.com.evil.example.invalid/a.jpg"])
def test_image_host_is_confined_after_paid_lookup(tmp_path: Path, url: str) -> None:
    transport = FakeTransport([lookup(url=url)])
    with pytest.raises(XError) as caught:
        adapter(tmp_path, transport).fetch_image(POST_SOURCE, original=False)
    assert len(transport.calls) == 1 and caught.value.cost_usd == 0.01


@pytest.mark.parametrize("body", [b"GIF89afake", b"<html>not an image</html>", b"x" * (MAX_IMAGE_BYTES + 1)])
def test_image_size_and_headers_are_checked(tmp_path: Path, body: bytes) -> None:
    transport = FakeTransport([lookup(), HttpResponse(200, {"content-type": "image/png"}, body)])
    with pytest.raises(XError) as caught:
        adapter(tmp_path, transport).fetch_image(POST_SOURCE, original=False)
    assert caught.value.cost_usd == 0.01


@pytest.mark.parametrize("first,downloads,expected", [
    (response({}, 403), [], 0), (TransportError("fake-timeout"), [], 0.01),
    (response({}), [], 0.01), (lookup(), [HttpResponse(200, {}, PNG)], 0.01),
    (lookup(), [response({}, 403)], 0.01),
])
def test_image_view_reserves_and_settles_known_rejected_and_unknown_results(
    stickers: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    first: HttpResponse | Exception, downloads: list[HttpResponse], expected: float,
) -> None:
    run = stickers
    transport = FakeTransport([first, *downloads])
    x = adapter(tmp_path / "auth", transport)
    connect(run, x)
    fetch = x.fetch_image
    def reserved(source: Json, *, original: bool) -> FetchedImage:
        reservations = run.engine.budget.current(NOW)["reservations"].values()
        assert [float(item["amount"]) for item in reservations if item["pool"] == "image_view"] == [0.01]
        return fetch(source, original=original)
    monkeypatch.setattr(x, "fetch_image", reserved)
    result = core(run, "image_view", ref="x1")
    assert result.error == (not (downloads and downloads[0].status == 200))
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["image_view"]) == expected
    assert not run.engine.budget.current(NOW)["reservations"]


@pytest.mark.parametrize("status", [429, 401, 402, 404, None])
def test_image_cdn_failures_keep_backoff_unchanged_and_charge_lookup(
    stickers: SimpleNamespace, tmp_path: Path, caplog: pytest.LogCaptureFixture, status: int | None,
) -> None:
    download = (HttpResponse(status, {}, b"fictional CDN failure: payment required") if status is not None
                else TransportError("fictional-transport-detail"))
    transport = FakeTransport([lookup(), download])
    connect(stickers, adapter(tmp_path / "auth", transport))
    before = deepcopy(stickers.engine.backoff.data)
    with caplog.at_level("INFO"):
        result = core(stickers, "image_view", ref="x1")
    expected = f"Image download failed (HTTP {status})" if status is not None else "Image download failed"
    assert result.error and expected in result.data["platform_says"]
    assert "no HTTP status" in result.data["platform_says"]
    assert stickers.engine.backoff.data == before and not stickers.engine.backoff.paused(NOW)
    assert "action=x_auth_failed" not in caplog.text and "action=x_out_of_credits" not in caplog.text
    budget = stickers.engine.budget.current(NOW)
    assert float(stickers.store.data["platform_spend"]["2026-12"]["spent"]["image_view"]) == 0.01 and not budget["reservations"]
    assert stickers.engine.sessions.incoming.items["x1"].viewed is None
    assert len(transport.calls) == 2


def test_image_view_ignores_low_allowance_and_unknown_refs_do_not_fetch(stickers: SimpleNamespace, tmp_path: Path) -> None:
    x = adapter(tmp_path / "auth", FakeTransport([lookup(), HttpResponse(200, {}, PNG)]))
    connect(stickers, x)
    stickers.engine.budget.limit = stickers.engine.budget.limit.__class__("0.005")
    assert not core(stickers, "image_view", ref="x1").error
    assert stickers.engine.budget.remaining(NOW) == stickers.engine.budget.limit
    assert core(stickers, "image_view", ref="x99").error
    assert len(x.auth.transport.calls) == 2


@pytest.mark.parametrize("kind,preview", [("photo", ""), ("video", "preview frame of a video"),
                                        ("animated_gif", "preview frame of an animated GIF")])
def test_viewed_image_reaches_next_call_once_and_ref_expires(stickers: SimpleNamespace, tmp_path: Path,
                                                           kind: str, preview: str) -> None:
    run = stickers
    transport = FakeTransport([lookup(kind), HttpResponse(200, {}, PNG)])
    connect(run, adapter(tmp_path / "auth", transport))
    run.provider.script.extend([reply("image_view", ref="x1"), reply("drawing_list"), ChatResult()])
    scope = Scope("main")
    run.engine.sessions.run(scope, "system", "[image x1]", [], NOW, Limits(), [])
    messages = run.provider.calls[1][0]
    output = next(json.loads(item["content"])["data"] for item in messages
                  if item["role"] == "tool" and item.get("name") == "image_view")
    assert output == {"ref": "x1", "kind": kind, "width": 1, "height": 1}
    assert any(part["type"] == "image" for item in messages if isinstance(item.get("content"), list) for part in item["content"])
    assert "[Image x1]" in json.dumps(messages) and preview in json.dumps(messages)
    assert not any(part["type"] == "image" for item in run.provider.calls[2][0]
                   if isinstance(item.get("content"), list) for part in item["content"])
    run.engine.sessions.run(scope, "system", "a new session", [], NOW, Limits(), [])
    assert core(run, "image_view", ref="x1").error and len(transport.calls) == 2


@pytest.mark.parametrize("has_keys", [True, False])
def test_private_media_decrypts_with_in_memory_conversation_keys(stickers: SimpleNamespace, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch, has_keys: bool) -> None:
    run = stickers
    x, transport, fake = platform(tmp_path / "auth", monkeypatch, [public(), HttpResponse(200, {}, b"fake-ciphertext")])
    fake.media_result = PNG
    fake.messages["encoded-3000001"] = message(images=[{"media_hash_key": "fake-hash", "width": 1, "height": 1, "filename": "fake.png"}])
    keys = {"1": b"fictional-conversation-secret"}
    if has_keys:
        fake.conversation_keys[CONVERSATION] = keys
    assert x.chat.ready()
    events = x.chat.events(CONVERSATION, [encrypted(conversation_key_version="1")], [])
    assert events[0].text == "private &amp; text" and events[0].raw["media"][0]["key_version"] == "1"
    assert "encoded_event" not in events[0].raw["media"][0]
    connect(run, x)
    run.engine.sessions.prepare_events([event_data(events[0])])
    run.store.data["adapter_data"]["x"] = x.data
    assert not core(run, "image_view", ref="x1").error
    assert urlsplit(transport.calls[-1][1]).path == "/2/chat/media/1000002-1000003/fake-hash"
    decrypts = [value for name, value in fake.calls if name == "decrypt_file"]
    assert decrypts == [(b"fake-ciphertext", "encoded-3000001", keys if has_keys else None, "fake-hash")]
    assert float(run.store.data["platform_spend"]["2026-12"]["spent"]["image_view"]) == 0
    assert "fictional-conversation-secret" not in run.store.path.read_text(encoding="utf-8")
    # Saving private images reuses decrypted bytes and makes no HTTP request.
    count = len(transport.calls)
    result = core(run, "sticker_save", ref="x1", name="private-wave", shows="cat", use_when="greet")
    assert result.data == {"id": "c0001", "name": "private-wave"} and len(transport.calls) == count
    assert run.engine.drawings.image("private-wave") == (PNG, "image/png")
    assert "saved from a private message from x:1000003" in run.engine.drawings.card_text("c0001")


def test_private_decryption_failure_is_sanitized_and_keys_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                              caplog: pytest.LogCaptureFixture) -> None:
    x, _, fake = platform(tmp_path, monkeypatch, [public(), HttpResponse(200, {}, b"fake-ciphertext")])
    assert x.chat.ready()
    fake.conversation_keys[CONVERSATION] = {"1": b"fictional-secret-one"}
    x.chat.decrypt([])
    fake.conversation_keys[CONVERSATION] = {"2": b"fictional-secret-two"}
    x.chat.decrypt([])
    assert x.chat.conversation_keys[CONVERSATION] == {"1": b"fictional-secret-one", "2": b"fictional-secret-two"}
    fake.media_result = ValueError("fictional-secret-one private body")
    source = {"kind": "x_chat", "conversation_id": CONVERSATION, "media_hash_key": "fake-hash", "encoded_event": "fake-event"}
    with caplog.at_level("INFO"), pytest.raises(XError) as caught:
        x.fetch_image(source, original=False)
    assert caught.value.says == "This image cannot be opened right now" and caught.value.cost_usd == 0
    assert "action=x_chat_media_failed" in caplog.text
    assert "fictional-secret" not in caplog.text + json.dumps(x.data) and "private body" not in caplog.text


def test_private_media_without_chat_returns_english_error(tmp_path: Path) -> None:
    transport = FakeTransport([])
    x = adapter(tmp_path, transport)
    assert x.chat is None
    source = {"kind": "x_chat", "conversation_id": CONVERSATION, "media_hash_key": "fake-hash"}
    with pytest.raises(XError) as caught:
        x.fetch_image(source, original=False)
    assert caught.value.says == "This image cannot be opened right now" and caught.value.cost_usd == 0
    assert not transport.calls


def test_sdk_decrypt_file_uses_keyword_media_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[tuple[object, ...], Json]] = []
    def parameters(*args: object, **kwargs: object) -> object:
        calls.append((args, kwargs))
        return "fake-params"
    sdk = SimpleNamespace(DecryptFileParams=parameters, ChatXdkError=RuntimeError)
    monkeypatch.setattr(crypto_module, "_sdk", lambda: sdk)
    crypto = XdkChatCrypto()
    crypto.chat = SimpleNamespace(decrypt_file=lambda params: PNG if params == "fake-params" else b"")
    assert crypto.decrypt_file(b"cipher", "event", {"1": b"key"}, "hash") == PNG
    assert calls == [((b"cipher", "event", {"1": b"key"}), {"media_hash_key": "hash"})]


def test_save_post_uses_original_url_and_collected_image_can_be_drawn_and_posted(stickers: SimpleNamespace,
                                                                               tmp_path: Path) -> None:
    run = stickers
    original_url = URL + "?name=orig&format=jpg&keep=fake"
    original = PNG + b"fictional-original"
    transport = FakeTransport([lookup(url=original_url), HttpResponse(200, {}, PNG), HttpResponse(200, {}, original),
                               response({"data": {"id": "5000001"}}), response({"data": {"id": "2000009"}})])
    x = adapter(tmp_path / "auth", transport)
    connect(run, x)
    assert core(run, "sticker_save", ref="x1", name="wave", shows="cat", use_when="greet").error
    assert not transport.calls
    assert not core(run, "image_view", ref="x1").error
    result = core(run, "sticker_save", ref="x1", name="wave", shows="cat", use_when="greet")
    assert result.data == {"id": "c0001", "name": "wave"}
    assert transport.calls[2][1] == original_url and transport.calls[2][2] == {}
    assert sum("/2/tweets/2000001" in call[1] for call in transport.calls) == 1
    assert run.engine.drawings.image("wave") == (original, "image/png")
    assert "saved from https://x.com/i/status/2000001, 2026-12-04." in run.engine.drawings.card_text("c0001")
    assert not core(run, "draw", model="imagine", prompt="cat", references=["wave"]).error
    assert run.engine.sessions.image_providers["imagine"].calls[0][1] == [ImageData(original, "image/png")]
    run.store.data["session_rounds"]["main"] = "fake-round"
    spec = next(spec for spec in x.public_tools() if spec.name == "x_post")
    result = run.engine.sessions._platform(ToolCall("post", "x_post", {"images": ["wave"]}), Scope("main"),
        x, spec, [], NOW, Limits())
    assert not result.error and transport.body()["media"] == {"media_ids": ["5000001"]}
    assert base64.b64decode(transport.body(3)["media"]) == original


@pytest.mark.parametrize("kind", ["video", "animated_gif"])
def test_preview_frames_cannot_be_saved(stickers: SimpleNamespace, tmp_path: Path, kind: str) -> None:
    transport = FakeTransport([lookup(kind), HttpResponse(200, {}, PNG)])
    connect(stickers, adapter(tmp_path / "auth", transport))
    core(stickers, "image_view", ref="x1")
    result = core(stickers, "sticker_save", ref="x1", name="wave", shows="cat", use_when="greet")
    assert result.error and "only be previewed" in result.data
    assert len(transport.calls) == 2 and not stickers.engine.drawings.data["items"]


def test_save_dry_run_does_not_download_original_or_write(stickers: SimpleNamespace, runtime: RuntimeFactory,
                                                        tmp_path: Path) -> None:
    run = runtime(settings=stickers.config, data_dir=tmp_path / "dry", dry_run=True)
    x = adapter(tmp_path / "auth", FakeTransport([lookup(), HttpResponse(200, {}, PNG)]))
    connect(run, x)
    assert not core(run, "image_view", ref="x1").error
    result = core(run, "sticker_save", ref="x1", name="wave", shows="cat", use_when="greet")
    assert result.data["dry_run"] and len(x.auth.transport.calls) == 2
    assert not run.data_dir.exists() and not run.engine.drawings.data["items"]


def test_collected_upload_and_remote_recovery_use_collected_directory(runtime: RuntimeFactory,
                                                                   tmp_path: Path) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV, "fictional-key", server)
    run = runtime(backend=client)
    run.engine.drawings.collect(PNG, "image/png", {"kind": "x_post", "post_id": "2000001"})
    run.engine.drawings.rename("c0001", "wave", "cat", "greet")
    run.engine.synchronize(NOW)
    uri = ROOT_URI + "media/collected/c0001/c0001.png"
    assert server.images[uri] == (PNG, "image/png")
    run.engine.drawings.file("wave").unlink()
    assert run.engine.drawings.image("wave") == (PNG, "image/png")
    assert parse_qs(urlsplit(server.calls[-1][1]).query)["uri"] == [uri]
    restored = runtime(backend=client, data_dir=tmp_path / "restored")
    assert restored.engine.drawings.resolve("wave")["card"]["shows"] == "cat"
    assert restored.engine.drawings.card_path("c0001").is_file()
    assert restored.engine.drawings.image("wave") == (PNG, "image/png")


def test_old_recall_is_completed_in_memory_without_a_write(tmp_path: Path, config: InstanceConfig) -> None:
    old = deepcopy(DEFAULT_RECALL)
    for scene in old["scenes"].values():
        scene.pop("stickers")
    assert valid_recall(old)
    uri = ROOT_URI + "subconscious/recall.json"
    run = build_dream(tmp_path, config, files={uri: json.dumps(old)})
    actual = read_recall(run.client)
    assert actual == DEFAULT_RECALL and json.loads(run.transport.files[uri]) == old
    assert all(call[0] == "GET" for call in run.transport.calls)


@pytest.mark.parametrize("value", [-1, 1.0, True, "1", None])
def test_recall_rejects_invalid_sticker_counts(value: object) -> None:
    rule = deepcopy(DEFAULT_RECALL)
    rule["scenes"]["dm"]["stickers"] = value
    assert not valid_recall(rule)


def test_intuition_uses_card_order_and_scene_counts(stickers: SimpleNamespace, tmp_path: Path,
                                                   config: InstanceConfig) -> None:
    store = stickers.engine.drawings
    first, second = named(store), named(store, "hello")
    root = ROOT_URI + "media/cards/"
    rules = deepcopy(DEFAULT_RECALL)
    rules["scenes"]["main"]["stickers"] = 1
    rules["scenes"]["main_mentions"]["stickers"] = 3
    rules["impressions"] = {"profile": False, "search": 0}
    run = build_dream(tmp_path / "dream", config, files={ROOT_URI + "subconscious/recall.json": json.dumps(rules)})
    run.transport.hits = [{"uri": root + second["id"] + ".md", "score": 0.9},
                          {"uri": root + first["id"] + ".md", "score": 0.8}, {"uri": root + "d9999.md", "score": 0.7}]
    intuition = Intuition(run.client, run.config, drawings=lambda: store)
    events = [{"kind": "mention", "platform": "x", "author_id": "1000003", "text": "cat" * 500}]
    text = intuition.render(Scope("main"), events)
    assert text.startswith("## Intuition\n")
    assert text.index("A sticker comes to mind: hello — use when Greeting someone") < text.index("A sticker comes to mind: wave")
    assert intuition.scene(Scope("main"), events)["stickers"] == 3
    searches = [json.loads(call[3]) for call in run.transport.calls if call[1].endswith("search/find")]
    assert searches == [{"query": ("cat" * 500)[:1000], "target_uri": root, "limit": 3, "level": [2]}]
    count = len(run.transport.calls)
    intuition.recall["scenes"]["main"]["stickers"] = 0
    intuition.recall["scenes"]["main_mentions"]["stickers"] = 0
    assert intuition.render(Scope("main"), events) == "" and len(run.transport.calls) == count
    intuition.recall["scenes"]["main"]["stickers"] = 1
    assert intuition.render(Scope("main"), []) == "" and len(run.transport.calls) == count


def test_sticker_search_failure_preserves_habit_lines(stickers: SimpleNamespace, tmp_path: Path,
                                                    config: InstanceConfig, caplog: pytest.LogCaptureFixture) -> None:
    named(stickers.engine.drawings)
    rules = deepcopy(DEFAULT_RECALL)
    rules["impressions"] = {"profile": False, "search": 0}
    rules["scenes"]["main_mentions"]["search"] = 0
    files = {ROOT_URI + "subconscious/habits.json": json.dumps({"version": 1, "items": [habit()]}),
             ROOT_URI + "subconscious/recall.json": json.dumps(rules)}
    run = build_dream(tmp_path / "dream", config, files=files)
    run.transport.failures[("POST", "search/find")] = 1
    with caplog.at_level("INFO"):
        text = Intuition(run.client, run.config, drawings=lambda: stickers.engine.drawings).render(Scope("main"),
            [{"kind": "mention", "platform": "x", "author_id": "1000003", "text": "cat"}])
    assert "You tend to listen." in text and "A sticker comes to mind" not in text
    assert "action=intuition_stickers_failed" in caplog.text


def test_dream_sticker_input_validation_recall_and_journal_replay(stickers: SimpleNamespace, tmp_path: Path,
                                                               config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
                                                               caplog: pytest.LogCaptureFixture) -> None:
    named(stickers.engine.drawings)
    named(stickers.engine.drawings, "hello")
    rules = deepcopy(DEFAULT_RECALL)
    rules["scenes"]["dm"]["stickers"] = 2
    output = {"recall": rules, "sticker_notes": [
        {"id": "d0001", "note": "Someone laughed after I sent it."},
        {"id": "d0001", "note": "duplicate"}, {"id": "d9999", "note": "missing"},
        {"id": "d0002", "note": "a" * 301}, {"id": "d0002", "note": " "},
    ]}
    run = build_dream(tmp_path / "dream", config, script=[ChatResult(json.dumps(output), cost_usd=0.1)])
    run.dreamer.drawings = stickers.engine.drawings
    add_material(run, "A sticker was sent, then someone laughed.")
    discard = run.material.discard
    def interrupted(maximum: int) -> None:
        raise OSError("fictional crash after applying notes")
    monkeypatch.setattr(run.dreamer.material, "discard", interrupted)
    with caplog.at_level("INFO"):
        run.dreamer.run(NOW)
    assert caplog.text.count("action=dream_sticker_note_skipped") == 4
    assert run.dreamer.journal.exists()
    payload = json.loads(run.provider.calls[0][0][1]["content"])
    assert payload["stickers"] == [{"id": "d0001", "name": "wave", "use_when": "Greeting someone"},
                                   {"id": "d0002", "name": "hello", "use_when": "Greeting someone"}]
    day = NOW.astimezone(config.zone).date().isoformat()
    assert stickers.engine.drawings.resolve("d0001")["card"]["notes"] == [
        {"date": day, "text": "Someone laughed after I sent it."}]
    assert json.loads(run.transport.files[ROOT_URI + "subconscious/recall.json"])["scenes"]["dm"]["stickers"] == 2
    monkeypatch.setattr(run.dreamer.material, "discard", discard)
    run.dreamer.run(NOW + timedelta(days=1))
    assert len(run.provider.calls) == 1 and not run.dreamer.journal.exists()
    assert len(stickers.engine.drawings.resolve("d0001")["card"]["notes"]) == 1
    assert f"- {day}: Someone laughed after I sent it." in stickers.engine.drawings.card_text("d0001")
    assert stickers.engine.drawings.pending_cards()
    assert len(run.store.data["maintenance"][NOW.strftime("%Y-%m")]) == 1


def test_heartbeat_numbers_prompt_but_archives_generic_media(runtime: RuntimeFactory, config: InstanceConfig) -> None:
    incoming = replace(event("2000001"), raw={"media": [POST_SOURCE]})
    run = runtime(events=(incoming,), script=[ChatResult()])
    run.engine.run(NOW)
    assert "[image x1]" in run.provider.calls[0][0][1]["content"]
    assert run.engine.sessions.incoming.items["x1"].viewed is None
    captures = run.engine._captures(Scope("main"), [event_data(incoming)], "generic [image]", run.engine.sessions.recorded)
    assert "[image x" not in json.dumps([record.messages for record in captures])
    assert "[image]" in json.dumps([record.messages for record in captures])


def test_prices_are_configurable_and_version_updates_are_current(tmp_path: Path, stickers: SimpleNamespace) -> None:
    assert DEFAULT_PRICES["image_lookup_post"] == 0.010 and DEFAULT_PRICES["chat_media_download"] == 0
    data = sample()
    from tests.fakes.x import settings
    data["adapters"]["x"] = settings(prices={"image_lookup_post": 0.02, "chat_media_download": 0.001})
    configured = load_config(save(tmp_path, data))
    assert configured.adapters["x"]["prices"]["image_lookup_post"] == 0.02
    assert configured.adapters["x"]["prices"]["chat_media_download"] == 0.001
    specs = {tool.name: tool for tool in stickers.engine.sessions.tools(Scope("main"))[0]}
    assert "$" not in specs["image_view"].description and "tokens cost money" in specs["image_view"].description
    assert all("Free" in specs[name].description for name in ("sticker_search", "drawing_name", "sticker_save"))
    assert "copyright" in specs["sticker_save"].description and "privacy" in specs["sticker_save"].description
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == __version__ == "0.12.1"
    assert "## 0.9.0\n" in (ROOT / "UPDATES.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("data,mime", [(b"\xff\xd8\xfffictional", "image/jpeg"),
                                     (b"RIFF1234WEBPfictional", "image/webp"), (PNG, "image/png")])
def test_incoming_mime_is_sniffed_and_configured_lookup_price_is_charged(stickers: SimpleNamespace,
                                                                      tmp_path: Path, data: bytes, mime: str) -> None:
    x = adapter(tmp_path / "auth", FakeTransport([lookup(), HttpResponse(200, {"content-type": "text/plain"}, data)]),
                prices={"image_lookup_post": 0.02})
    connect(stickers, x)
    assert not core(stickers, "image_view", ref="x1").error
    assert stickers.engine.sessions.incoming.items["x1"].viewed.mime == mime
    assert float(stickers.store.data["platform_spend"]["2026-12"]["spent"]["image_view"]) == 0.02
