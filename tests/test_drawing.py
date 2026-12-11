"""configuration, image vendors, drawing lifecycle and durable sanitization."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from types import SimpleNamespace
import tomllib
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import NOW, ROOT, RuntimeFactory, event
from tests.fakes.images import FakeImageProvider, KEY, PNG, settings
from tests.fakes.openviking import OpenVikingTransport
from tests.fakes.transport import FakeTransport, response
from tests.test_config import sample, save
from tests.test_providers import model, payload
from tests.test_sessions import reply
from vessel import __version__
from vessel.config import ConfigError, InstanceConfig, load_config
from vessel.core.dream import DreamMaterial
from vessel.core.drawings import DrawingStore, ReferenceImages, atomic_bytes
from vessel.core.messages import content_text
from vessel.core.session import Limits
from vessel.http import HttpResponse, TransportError
from vessel.images import build_image_provider
from vessel.images.xai import XaiImageProvider
from vessel.memory.openviking import OpenVikingClient
from vessel.memory.ov_sessions import SessionCapture, capture_messages
from vessel.types import ChatResult, ImageData, ImageError, ImageResult, Json, MemoryUnavailable, Scope, SessionRecord, ToolCall

ENCODED = base64.b64encode(PNG).decode("ascii")
OV_SETTINGS = {"url": "https://ov.example.invalid", "root_uri": "viking://user/example/resources/bot/"}


def images(**changes: object) -> Json:
    return {"models": {"imagine": settings(**changes)}, "references": {"base-sheet": "media/sheet.png"}}


def drawing_call(**changes: object) -> ChatResult:
    return reply("draw", **{"model": "imagine", "prompt": "fictional-prompt-marker", **changes})


def attach(run: SimpleNamespace, fake: FakeImageProvider) -> None:
    run.engine.sessions.image_providers = {"imagine": fake}


def blocks(messages: list[Json], kind: str) -> list[Json]:
    return [part for message in messages if isinstance(message.get("content"), list)
            for part in message["content"] if part["type"] == kind]


def test_valid_config_defaults_and_no_image_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                runtime: RuntimeFactory) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    data = sample()
    data["images"] = images()
    del data["images"]["models"]["imagine"]["reference_price"]
    config = load_config(save(tmp_path, data))
    assert config.images["models"]["imagine"]["reference_price"] == 0
    assert KEY not in repr(config)
    for configured in (None, {"models": {}, "references": {}}):
        selected = replace(config, images=configured or {})
        run = runtime(settings=selected)
        assert "draw" not in {tool.name for tool in run.engine.sessions.tools(Scope("main"))[0]}


@pytest.mark.parametrize("change", [
    {"protocol": "unknown_images"}, {"reference_price": -0.01}, {"reference_price": float("inf")},
    {"options": []}, {"options": [{"price_per_image": -1}]}, {"options": [{"price_per_image": float("nan")}]},
    {"options": [{"price_per_image": True}]}, {"options": [{}]}, {"options": "invalid"}, {"api_key_env": "missing-name"},
])
def test_invalid_model_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Json) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    data = sample()
    data["images"] = images(**change)
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("name", ["Bad", "bad_name", "-bad", "", "a" * 41])
@pytest.mark.parametrize("section", ["models", "references"])
def test_invalid_config_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, section: str) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    data = sample()
    data["images"] = images()
    data["images"][section] = {name: settings() if section == "models" else "media/sheet.png"}
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


@pytest.mark.parametrize("path", ["../sheet.png", "media/../sheet.png", "/sheet.png", "C:/sheet.png", "media\\sheet.png", "%2e%2e/sheet.png"])
def test_invalid_reference_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    data = sample()
    data["images"] = {"models": {}, "references": {"sheet": path}}
    with pytest.raises(ConfigError):
        load_config(save(tmp_path, data))


def test_missing_env_and_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXAMPLE_IMAGE_KEY", raising=False)
    data = sample()
    data["images"] = images()
    loaded = load_config(save(tmp_path, data))
    assert loaded.images["models"]["imagine"]["api_key_env"] == "EXAMPLE_IMAGE_KEY"
    with pytest.raises(ConfigError, match="EXAMPLE_IMAGE_KEY"):
        build_image_provider("imagine", settings(), {})
    with pytest.raises(ConfigError, match="protocol"):
        build_image_provider("imagine", settings(protocol="unknown"), {"EXAMPLE_IMAGE_KEY": KEY})
    assert isinstance(build_image_provider("imagine", settings(), {"EXAMPLE_IMAGE_KEY": KEY}, transport=FakeTransport([])), XaiImageProvider)


@pytest.mark.parametrize("references", [[], [ImageData(PNG, "image/png")] * 6])
def test_xai_routes_options_data_uri_and_actual_cost(references: list[ImageData]) -> None:
    transport = FakeTransport([response({"data": [{"b64_json": ENCODED}], "usage": {"cost_in_usd_ticks": 250000000}})])
    provider = XaiImageProvider(settings(), KEY, transport)
    result = provider.generate("example <IMAGE_0>", references, {"quality": "medium", "resolution": "2k", "price_per_image": 0.08})
    assert result == ImageResult(PNG, "image/png", 0.025)
    assert transport.calls[0][1].endswith("/images/edits" if references else "/images/generations")
    body = transport.body()
    assert body["quality"] == "medium" and body["resolution"] == "2k" and "price_per_image" not in body
    assert body["n"] == 1 and body["response_format"] == "b64_json"
    if references:
        assert body["images"] == [{"url": "data:image/png;base64," + ENCODED}] * 6
    else:
        assert "images" not in body
    assert provider.estimate(len(references), {"price_per_image": 0.08}) == pytest.approx(0.08 + len(references) * 0.01)


@pytest.mark.parametrize("data,mime", [(b"\xff\xd8\xfftest", "image/jpeg"), (b"RIFF1234WEBPtest", "image/webp"), (b"unknown", "image/jpeg")])
def test_xai_missing_mime_and_usage(data: bytes, mime: str) -> None:
    provider = XaiImageProvider(settings(), KEY, FakeTransport([response({"data": [{"b64_json": base64.b64encode(data).decode("ascii")} ]})]))
    assert provider.generate("example", [], {"price_per_image": 0}).mime == mime


@pytest.mark.parametrize("cost", [None, 0.03])
def test_xai_filtered_result_keeps_reported_cost(cost: float | None) -> None:
    body = {"data": [], "usage": {} if cost is None else {"cost_in_usd_ticks": 300000000}}
    with pytest.raises(ImageError) as caught:
        XaiImageProvider(settings(), KEY, FakeTransport([response(body)])).generate("example", [], {"price_per_image": 0.02})
    assert caught.value.status == 200 and "no image was generated" in caught.value.says
    assert caught.value.cost_usd == cost


@pytest.mark.parametrize("status,kind", [(400, "rejected"), (429, "rate_limited"), (401, "auth"), (402, "auth"), (403, "auth")])
def test_xai_error_redaction_truncation_and_backoff(status: int, kind: str) -> None:
    transport = FakeTransport([HttpResponse(status, {"Retry-After": "120"}, (KEY + "x" * 700).encode())])
    with pytest.raises(ImageError) as caught:
        XaiImageProvider(settings(), KEY, transport).generate("example", [], {"price_per_image": 0.02})
    error = caught.value
    assert error.status == status and error.kind == kind and error.cost_usd is None
    assert KEY not in error.says + str(error) and len(error.says) == 500 and "[redacted]" in error.says
    if status == 429:
        assert error.until is not None and 0 < (error.until - datetime.now(timezone.utc)).total_seconds() <= 120


def test_xai_transport_failure_is_sanitized() -> None:
    with pytest.raises(ImageError) as caught:
        XaiImageProvider(settings(), KEY, FakeTransport([TransportError(KEY)])).generate("example", [], {"price_per_image": 0.02})
    assert caught.value.kind == "unknown" and KEY not in str(caught.value) + caught.value.says


def test_draw_reservation_storage_tools_and_logs(runtime: RuntimeFactory, config: InstanceConfig,
                                               monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), script=[drawing_call(references=["base-sheet", "base-sheet"]),
        reply("drawing_name", id="d0001", name="wave", shows="A waving figure", use_when="Greeting someone"), ChatResult()])
    run.engine.references.cache["base-sheet"] = ImageData(PNG, "image/png")
    def reserved() -> None:
        holds = run.engine.budget.current(NOW)["reservations"].values()
        assert [float(item["amount"]) for item in holds if item["pool"] == "draw"] == [0.04]
    fake = FakeImageProvider(before_generate=reserved)
    attach(run, fake)
    with caplog.at_level(logging.INFO):
        limits = run.engine.run(NOW)
    item = run.engine.drawings.resolve("wave")
    assert item["id"] == "d0001" and item["cost_usd"] == 0.025 and run.engine.drawings.image("wave") == (PNG, "image/png")
    assert len(fake.calls[0][1]) == 2 and limits.actions == 0 and limits.tool_calls == 2
    assert float(run.engine.budget.current(NOW)["spent"]["draw"]) == 0.025
    assert "action=draw model=imagine id=d0001 cost_usd=0.025" in caplog.text and "fictional-prompt-marker" not in caplog.text
    for scope in (Scope("main"), Scope("dm", "x")):
        tools = {tool.name: tool for tool in run.engine.sessions.tools(scope)[0]}
        assert {"draw", "drawing_view", "drawing_list", "drawing_name"} <= tools.keys()
        assert tools["draw"].parameters["properties"]["model"]["enum"] == ["imagine"]
        assert "base-sheet" in tools["draw"].description and "$0.0200" in tools["draw"].description


def test_draw_insufficient_budget_allows_other_tools(runtime: RuntimeFactory, config: InstanceConfig,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, usd_per_month=0.01, images=images()),
                  script=[drawing_call(), reply("drawing_list"), ChatResult()])
    fake = FakeImageProvider()
    attach(run, fake)
    limits = run.engine.run(NOW)
    assert not fake.calls and not limits.blocked and not limits.budget_blocked
    assert limits.tool_calls == 2 and not run.engine.budget.current(NOW)["reservations"]
    assert "Insufficient budget" in run.provider.calls[1][0][-1]["content"]


@pytest.mark.parametrize("result,expected", [(ImageResult(PNG, "image/png"), 0.02),
    (ImageError(200, "filtered", cost_usd=0.03), 0.03), (ImageError(400, "vendor refused"), 0)])
def test_draw_settlement(runtime: RuntimeFactory, config: InstanceConfig, monkeypatch: pytest.MonkeyPatch,
                         result: ImageResult | ImageError, expected: float) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), script=[drawing_call(), ChatResult()])
    attach(run, FakeImageProvider(result))
    run.engine.run(NOW)
    assert float(run.engine.budget.current(NOW)["spent"]["draw"]) == expected
    assert not run.engine.budget.current(NOW)["reservations"]
    if isinstance(result, ImageError):
        tool = json.loads(run.provider.calls[1][0][-1]["content"])
        assert tool["data"] == {"error": "rejected", "status": result.status, "vendor_says": result.says}


def test_draw_dry_run_has_no_generation_or_writes(runtime: RuntimeFactory, config: InstanceConfig,
                                                monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), dry_run=True, script=[drawing_call(references=["base-sheet"]), ChatResult()])
    fake = FakeImageProvider()
    attach(run, fake)
    with caplog.at_level(logging.INFO):
        run.engine.run(NOW)
    assert not fake.calls and not run.data_dir.exists()
    assert '"id": "d-dry-run"' in run.provider.calls[1][0][-1]["content"]
    assert "action=dry_run_would tool=draw" in caplog.text


def test_drawing_images_are_sent_once_and_view_can_show_again(runtime: RuntimeFactory, config: InstanceConfig,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), script=[drawing_call(), reply("drawing_list"),
                    reply("drawing_view", id="d0001"), ChatResult()])
    attach(run, FakeImageProvider())
    run.engine.run(NOW)
    calls = [call[0] for call in run.provider.calls]
    assert blocks(calls[1], "image") == [{"type": "image", "mime": "image/png", "data": ENCODED}]
    assert "[Drawing d0001]" in json.dumps(calls[1])
    assert not blocks(calls[2], "image") and "[image d0001 shown]" in json.dumps(calls[2])
    assert len(blocks(calls[3], "image")) == 1
    assert not blocks(run.engine.sessions.recorded, "image")


def test_dm_drawing_can_reference_and_rename_old_drawings(runtime: RuntimeFactory, config: InstanceConfig,
                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), events=(event("dm-example", kind="dm"),), script=[
        ChatResult(),
        drawing_call(references=["wave"]), reply("drawing_name", id="d0002", name="wave", shows="A wave", use_when="Greeting"),
        reply("drawing_list"), ChatResult(), ChatResult()])
    run.engine.drawings.add(PNG, "image/png", {"name": "wave", "prompt": "old image"})
    fake = FakeImageProvider()
    attach(run, fake)
    run.engine.run(NOW)
    assert fake.calls[0][1] == [ImageData(PNG, "image/png")]
    assert run.engine.drawings.resolve("wave")["id"] == "d0002"
    assert run.engine.drawings.resolve("d0001")["name"] is None
    assert blocks(run.provider.calls[2][0], "image")
    records = run.engine._captures(Scope("dm", "x", "c1", "1000002"),
        [{"platform": "x", "author_id": "1000002", "event_id": "dm-example", "text": "example",
          "created_at": NOW.isoformat()}], "example", run.provider.calls[2][0])
    assert "[image d0002]" in json.dumps(records[0].messages)
    assert ENCODED not in json.dumps(records[0].messages)


@pytest.mark.parametrize("option", [-1, True, 2, "0"])
def test_invalid_draw_option_is_rejected_before_reservation(runtime: RuntimeFactory, config: InstanceConfig,
                                                          monkeypatch: pytest.MonkeyPatch, option: object) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), script=[drawing_call(option=option), ChatResult()])
    fake = FakeImageProvider()
    attach(run, fake)
    run.engine.run(NOW)
    assert not fake.calls and "draw" not in run.engine.budget.current(NOW)["spent"]


@pytest.mark.parametrize("kind,status", [("rate_limited", 429), ("auth", 401)])
def test_image_backoff_is_applied_and_reservation_is_released(runtime: RuntimeFactory, config: InstanceConfig,
                                                           monkeypatch: pytest.MonkeyPatch, kind: str, status: int) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    run = runtime(settings=replace(config, images=images()), script=[drawing_call()])
    attach(run, FakeImageProvider(ImageError(status, "vendor refused", kind=kind, until=NOW.replace(hour=9))))
    run.engine.run(NOW)
    assert run.engine.backoff.paused(NOW) and not run.engine.budget.current(NOW)["reservations"]
    assert float(run.engine.budget.current(NOW)["spent"]["draw"]) == 0


def test_multiple_drawings_follow_all_tool_results(runtime: RuntimeFactory, config: InstanceConfig,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_IMAGE_KEY", KEY)
    batch = ChatResult(tool_calls=(ToolCall("a", "draw", {"model": "imagine", "prompt": "first"}),
                                  ToolCall("b", "draw", {"model": "imagine", "prompt": "second"}),
                                  ToolCall("c", "do_nothing", {})))
    run = runtime(settings=replace(config, images=images()), script=[batch, ChatResult()])
    attach(run, FakeImageProvider())
    run.engine.run(NOW)
    messages = run.provider.calls[1][0]
    assert [item["role"] for item in messages[-4:]] == ["tool", "tool", "tool", "user"]
    assert len(blocks(messages, "image")) == 2 and len(run.engine.drawings.recent()) == 2


@pytest.mark.parametrize("protocol", ["openai_responses", "openai_chat", "anthropic_messages", "gemini"])
def test_provider_image_translation_and_constant_image_estimate(monkeypatch: pytest.MonkeyPatch, protocol: str) -> None:
    transport = FakeTransport([response(payload(protocol))])
    provider = model(monkeypatch, protocol, transport)
    messages = [{"role": "system", "content": "example"}, {"role": "user", "content": [
        {"type": "text", "text": "[Drawing d0001]"}, {"type": "image", "mime": "image/png", "data": ENCODED}]}]
    larger = deepcopy(messages)
    larger[1]["content"][1]["data"] *= 1000
    assert provider.estimate_max_cost(messages, [], 32) == provider.estimate_max_cost(larger, [], 32)
    no_image = deepcopy(messages)
    no_image[1]["content"].pop()
    assert provider.estimate_max_cost(messages, [], 32) - provider.estimate_max_cost(no_image, [], 32) == pytest.approx(2000 * 2 / 1e6)
    provider.chat(messages, [], 32)
    body = transport.body()
    if protocol == "openai_responses":
        assert body["input"][0]["content"] == [{"type": "input_text", "text": "[Drawing d0001]"},
            {"type": "input_image", "image_url": "data:image/png;base64," + ENCODED}]
    elif protocol == "openai_chat":
        assert body["messages"][1]["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64," + ENCODED}}
    elif protocol == "anthropic_messages":
        assert body["messages"][0]["content"][1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ENCODED}}
    else:
        assert body["contents"][0]["parts"][1] == {"inline_data": {"mime_type": "image/png", "data": ENCODED}}


def test_archive_and_dream_material_have_placeholders(runtime: RuntimeFactory) -> None:
    run = runtime()
    messages = [{"role": "user", "content": [{"type": "text", "text": "[Drawing d0007 (name: wave)]"},
                 {"type": "image", "mime": "image/png", "data": ENCODED}]}]
    captured = capture_messages(messages)
    assert "[image d0007]" in json.dumps(captured) and ENCODED not in json.dumps(captured)
    assert content_text([{"type": "image", "mime": "image/png", "data": ENCODED}]) == "[image]"
    DreamMaterial(run.store).append(Scope("main"), [], messages, NOW, "default", 0)
    material = (run.data_dir / "dream_material.jsonl").read_text(encoding="utf-8")
    assert ENCODED not in material and "[image d0007]" in material
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    SessionCapture(client, run.store, "example", run.config.zone).sync([SessionRecord("main", captured)], NOW)
    outbox = (run.data_dir / "session_outbox.jsonl").read_text(encoding="utf-8")
    assert ENCODED not in outbox + json.dumps(server.sessions)
    assert "[image d0007]" in json.dumps(server.sessions)


def test_store_names_increment_lists_and_recovery(tmp_path: Path) -> None:
    remote: list[str] = []
    def download(identity: str) -> tuple[bytes, str]:
        remote.append(identity)
        return PNG, "image/png"
    store = DrawingStore(tmp_path, download, clock=lambda: NOW)
    first = store.add(PNG, "image/png", {"name": "wave", "prompt": "a" * 150})
    second = store.add(PNG, "image/png", {})
    assert (first["id"], second["id"]) == ("d0001", "d0002")
    store.rename("d0002", "wave", "A wave", "Greeting")
    assert store.resolve("d0001")["name"] is None and store.resolve("wave")["id"] == "d0002"
    assert [item["id"] for item in store.recent(1)] == ["d0002"] and len(store.named()) == 1
    assert store.recent(0) == [] and store.resolve("wave")["created_at"] == NOW.isoformat()
    store.file("wave").unlink()
    assert store.image("wave") == (PNG, "image/png") and remote == ["d0002/d0002.png"]
    store.mark_uploaded("d0002")
    assert [item["id"] for item in store.pending_uploads()] == ["d0001"]
    loaded = DrawingStore(tmp_path, clock=lambda: NOW)
    loaded.file("wave").unlink()
    with pytest.raises(KeyError):
        loaded.image("wave")
    assert loaded.add(PNG, "image/png", {})["id"] == "d0003"
    assert json.loads(store.path.read_text(encoding="utf-8"))["next"] == 4


@pytest.mark.parametrize("name", ["d0001", "d12345", "UPPER", "bad_name", "-bad", "a" * 41])
def test_invalid_sticker_names(tmp_path: Path, name: str) -> None:
    store = DrawingStore(tmp_path)
    with pytest.raises(ValueError):
        store.add(PNG, "image/png", {"name": name})
    assert not store.path.exists()


def test_reference_cache_local_and_ov(tmp_path: Path) -> None:
    local = tmp_path / "sheet.png"
    atomic_bytes(local, PNG)
    references = ReferenceImages({"sheet": "sheet.png"}, tmp_path)
    assert references.image("sheet") == ImageData(PNG, "image/png")
    local.unlink()
    assert references.image("sheet").data == PNG
    with pytest.raises(ValueError):
        ReferenceImages({"sheet": "../sheet.png"}, tmp_path).image("sheet")
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    server.images[client.root_uri + "media/sheet.png"] = (PNG, "image/png")
    remote = ReferenceImages({"sheet": "media/sheet.png"}, download=lambda path: client.download_uri(client.root_uri + path))
    assert remote.image("sheet").data == remote.image("sheet").data == PNG
    assert len(server.calls) == 1 and "content/download?uri=" in server.calls[0][1]


@pytest.mark.parametrize("failed_step", ["resources/temp_upload", "resources"])
def test_ov_upload_retry_and_no_upload_in_local_or_dry_run(runtime: RuntimeFactory, failed_step: str) -> None:
    run = runtime()
    run.engine.drawings.add(PNG, "image/png", {})
    run.engine.synchronize(NOW)
    assert run.engine.drawings.pending_uploads()
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    run.engine.image_client = client
    server.failures[("POST", failed_step)] = 1
    run.engine.synchronize(NOW)
    assert run.engine.drawings.pending_uploads()
    run.engine.synchronize(NOW)
    assert not run.engine.drawings.pending_uploads()
    assert server.images[client.root_uri + "media/drawings/d0001/d0001.png"] == (PNG, "image/png")
    paths = [call[1].split("/api/v1/", 1)[1] for call in server.calls]
    assert [path for path in paths if path.startswith("resources")] == (
        ["resources/temp_upload"] if failed_step == "resources/temp_upload" else ["resources/temp_upload", "resources"]
    ) + ["resources/temp_upload", "resources"]
    indexes = [json.loads(body)["content"] for method, url, _, body, _ in server.calls
               if method == "POST" and url.endswith("/content/write")]
    assert [json.loads(index)["items"][0]["uploaded"] for index in indexes] == [False, True]
    dry = runtime(dry_run=True)
    dry.engine.image_client = client
    dry.engine.synchronize(NOW)
    assert len(server.calls) == len(paths)
    restored = DrawingStore(run.data_dir, lambda identity: client.download_uri(client.root_uri + "media/drawings/" + identity))
    restored.file("d0001").unlink()
    assert restored.image("d0001") == (PNG, "image/png")


@pytest.mark.parametrize("data,mime,suffix", [(PNG, "image/png", ".png"),
    (b"\xff\xd8\xffexample", "image/jpeg", ".jpg"), (b"RIFF1234WEBPexample", "image/webp", ".webp")])
def test_ov_uploaded_image_recovers_from_imported_file(runtime: RuntimeFactory, data: bytes,
                                                     mime: str, suffix: str) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    run = runtime(backend=client)
    run.engine.drawings.add(data, mime, {"name": "wave"})
    run.engine.synchronize(NOW)
    directory = client.root_uri + "media/drawings/d0001"
    assert server.images[directory + "/d0001" + suffix] == (data, mime)
    for uri in (directory, directory + "/"):
        with pytest.raises(MemoryUnavailable):
            client.download_uri(uri)
        assert server.request("GET", client.url + "/api/v1/content/download?uri=" + uri, {}, None, 30).status == 400
    run.engine.drawings.file("wave").unlink()
    assert run.engine.drawings.image("wave") == (data, mime)
    assert parse_qs(urlsplit(server.calls[-1][1]).query)["uri"] == [directory + "/d0001" + suffix]
    calls = len(server.calls)
    assert run.engine.drawings.image("d0001") == (data, mime) and len(server.calls) == calls


def test_ov_index_changes_are_mirrored_without_indexing(runtime: RuntimeFactory) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    run = runtime(backend=client)
    run.engine.synchronize(NOW)
    assert client.root_uri + "media/drawings.json" not in server.files
    run.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    run.engine.synchronize(NOW)
    index_uri = client.root_uri + "media/drawings.json"
    assert json.loads(server.files[index_uri]) == run.engine.drawings.data
    assert json.loads(server.files[index_uri])["items"][0]["uploaded"] is True
    run.engine.synchronize(NOW)
    writes = [json.loads(body) for method, url, _, body, _ in server.calls
              if method == "POST" and url.endswith("/content/write")]
    assert len(writes) == 1 and writes[0]["uri"] == index_uri and writes[0]["defer_processing"] is True
    run.engine.drawings.rename("d0001", "hello", "A wave", "Greeting")
    run.engine.synchronize(NOW)
    assert json.loads(server.files[index_uri])["items"][0]["name"] == "hello"
    assert sum(method == "POST" and url.endswith("/content/write") for method, url, _, _, _ in server.calls) == 3


def test_new_data_directory_restores_index_and_named_image(runtime: RuntimeFactory, tmp_path: Path) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    first = runtime(backend=client, data_dir=tmp_path / "first")
    first.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    first.engine.synchronize(NOW)
    first.engine.drawings.add(PNG, "image/png", {"name": "waiting"})
    server.failures[("POST", "resources/temp_upload")] = 1
    first.engine.synchronize(NOW)
    saved = deepcopy(first.engine.drawings.data)
    fresh = tmp_path / "fresh"
    assert not fresh.exists()
    second = runtime(backend=client, data_dir=fresh)
    assert second.engine.drawings.data == saved
    assert json.loads(second.engine.drawings.path.read_text(encoding="utf-8")) == saved
    assert second.engine.drawings.resolve("wave")["uploaded"] is True
    assert second.engine.drawings.resolve("waiting")["uploaded"] is False
    assert [item["id"] for item in second.engine.drawings.pending_uploads()] == ["d0002"]
    assert second.engine.drawings.index_for_upload() is None
    assert not second.engine.drawings.file("wave").exists()
    assert second.engine.drawings.image("wave") == (PNG, "image/png")
    assert parse_qs(urlsplit(server.calls[-1][1]).query)["uri"] == [client.root_uri + "media/drawings/d0001/d0001.png"]
    assert second.engine.drawings.add(PNG, "image/png", {})["id"] == "d0003"


@pytest.mark.parametrize("failure", ["missing", "unavailable", "invalid-json", "invalid-index"])
def test_unreadable_remote_index_starts_empty(runtime: RuntimeFactory, failure: str) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    uri = client.root_uri + "media/drawings.json"
    if failure == "unavailable":
        server.unavailable.add(uri)
    elif failure != "missing":
        server.files[uri] = "{" if failure == "invalid-json" else '{"next": 1, "items": [{"id": "../bad", "mime": "image/png"}]}'
    run = runtime(backend=client)
    assert run.engine.drawings.data == {"next": 1, "items": []}
    assert not run.engine.drawings.path.exists()
    run.engine.synchronize(NOW)
    assert not any(method == "POST" for method, _, _, _, _ in server.calls)


def test_existing_local_index_takes_priority(runtime: RuntimeFactory) -> None:
    run = runtime()
    run.engine.drawings.add(PNG, "image/png", {"name": "local"})
    server = OpenVikingTransport({OV_SETTINGS["root_uri"] + "media/drawings.json": '{"next": 1, "items": []}'})
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    restarted = runtime(backend=client, data_dir=run.data_dir)
    assert not server.calls and restarted.engine.drawings.resolve("local")["id"] == "d0001"
    restarted.engine.synchronize(NOW)
    assert json.loads(server.files[client.root_uri + "media/drawings.json"])["items"][0]["name"] == "local"


@pytest.mark.parametrize("failure", ["http", "unconfirmed"])
def test_ov_index_upload_retries_until_confirmed(runtime: RuntimeFactory, failure: str,
                                               caplog: pytest.LogCaptureFixture) -> None:
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    run = runtime(backend=client)
    run.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    if failure == "http":
        server.failures[("POST", "content/write")] = 1
    else:
        server.writes_stick = False
    with caplog.at_level(logging.INFO):
        run.engine.synchronize(NOW)
    assert "action=drawing_index_upload_failed" in caplog.text
    assert run.engine.drawings.index_for_upload() is not None
    server.writes_stick = True
    run.engine.synchronize(NOW)
    assert run.engine.drawings.index_for_upload() is None
    assert json.loads(server.files[client.root_uri + "media/drawings.json"]) == run.engine.drawings.data
    assert sum(url.endswith("/resources") for _, url, _, _, _ in server.calls) == 1
    calls = len(server.calls)
    run.engine.synchronize(NOW)
    assert len(server.calls) == calls


def test_local_and_dry_run_skip_remote_index(runtime: RuntimeFactory, tmp_path: Path) -> None:
    local = runtime(data_dir=tmp_path / "local")
    local.engine.drawings.add(PNG, "image/png", {"name": "wave"})
    local.engine.synchronize(NOW)
    assert local.engine.drawings.resolve("wave")["uploaded"] is False
    assert not local.backend.writes
    server = OpenVikingTransport()
    client = OpenVikingClient(OV_SETTINGS, "fictional-ov-key", server)
    for directory in (tmp_path / "empty-dry", local.data_dir):
        dry = runtime(backend=client, dry_run=True, data_dir=directory)
        dry.engine.synchronize(NOW)
    assert not server.calls and not (tmp_path / "empty-dry").exists()
    assert local.engine.drawings.resolve("wave")["uploaded"] is False


def test_drawing_version_and_updates() -> None:
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"] == __version__ == "0.12.1"
    updates = (ROOT / "UPDATES.md").read_text(encoding="utf-8")
    assert "## 0.8.0\n" in updates and "You will see each drawing" in updates and "`x_like` is gone" in updates
