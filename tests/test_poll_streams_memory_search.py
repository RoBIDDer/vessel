"""Selected X streams and source-only search results."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from tests.fakes.transport import FakeTransport, response
from tests.fakes.x import adapter, post
from tests.test_instance_store import ROOT_URI, SETTINGS
from tests.test_x_poll import query, state
from vessel.memory.cache import CachedMemory
from vessel.memory.openviking import OpenVikingMemory
from vessel.types import MemoryHit, ToolCall


@pytest.mark.parametrize("streams,price", [(["mentions"], float("inf")), (["dms"], 0), ([], 0), (None, float("inf"))])
def test_x_prices_only_requested_streams(tmp_path: Path, streams: list[str] | None, price: float) -> None:
    platform = adapter(tmp_path, FakeTransport([]))
    assert platform.streams == ("mentions", "dms")
    assert platform.price(ToolCall("poll", "x_poll", {"streams": streams})) == pytest.approx(price)


def test_only_mentions_preserves_dm_cursor_and_progress(tmp_path: Path) -> None:
    transport = FakeTransport([response({"data": [post("2000003")]})])
    platform = adapter(tmp_path, transport)
    unfinished = {"latest": "3000008", "next_token": "dm-page2", "done": False, "probed": True}
    result = platform.poll(state(streams=["mentions"], progress={"dm": deepcopy(unfinished)}))
    assert result.reached_cursor and json.loads(result.cursor) == {"mentions": "2000003", "dm": "3000000"}
    assert result.progress == {"dm": unfinished}
    assert len(transport.calls) == 1 and "/mentions?" in transport.calls[0][1]


def test_empty_stream_list_preserves_cursor_and_incomplete_progress(tmp_path: Path) -> None:
    transport = FakeTransport([])
    progress = {"dm": {"latest": "3000008", "next_token": "page2", "done": False}}
    result = adapter(tmp_path, transport).poll(state(streams=[], progress=progress))
    assert not transport.calls and result.reached_cursor and result.progress == progress
    assert json.loads(result.cursor) == {"mentions": "2000000", "dm": "3000000"}


def test_partial_selected_stream_finishes_without_restarting_other_stream(tmp_path: Path) -> None:
    transport = FakeTransport([response({"data": [post("2000004")], "meta": {"next_token": "page2"}}),
                               response({"data": [post("2000003")]})])
    platform = adapter(tmp_path, transport)
    unfinished = {"latest": "3000008", "next_token": "dm-page2", "done": False, "probed": True}
    first = platform.poll(state(streams=["mentions"], progress={"dm": deepcopy(unfinished)}, max_cost=0.075))
    assert not first.reached_cursor and first.progress["dm"] == unfinished
    second = platform.poll(state(streams=["mentions"], progress=first.progress))
    assert second.reached_cursor and second.progress == {"dm": unfinished}
    assert json.loads(second.cursor) == {"mentions": "2000004", "dm": "3000000"}
    assert len(transport.calls) == 2 and "pagination_token=page2" in transport.calls[-1][1]


@pytest.mark.parametrize("partial_error", [False, True])
def test_explicit_mentions_check_preserves_new_start_across_pages_or_retry(tmp_path: Path, partial_error: bool) -> None:
    first_page = {"data": [post("2000011")], "meta": {"next_token": "page2"}}
    if partial_error:
        first_page["errors"] = [{"parameter": "since_id"}]
    transport = FakeTransport([response(first_page), response({"data": [post("2000010")]})])
    platform = adapter(tmp_path, transport)
    progress = {"mentions": {"latest": "2000009", "done": True}, "dm": {"latest": "3000002", "done": True}}
    first = platform.poll(state(streams=["mentions"], progress=progress, max_cost=0.075))
    assert not first.reached_cursor and json.loads(first.cursor)["mentions"] == "2000000"
    assert first.progress["mentions"]["since_id"] == "2000009"
    assert first.progress["dm"] == progress["dm"] and progress["mentions"]["done"]
    second = platform.poll(state(streams=["mentions"], progress=first.progress))
    assert second.reached_cursor and second.progress == {"dm": progress["dm"]}
    assert json.loads(second.cursor) == {"mentions": "2000010" if partial_error else "2000011", "dm": "3000000"}
    assert query(transport, 0)["since_id"] == query(transport, 1)["since_id"] == ["2000009"]
    assert query(transport, 1).get("pagination_token") == (None if partial_error else ["page2"])
    assert len(transport.calls) == 2 and all("/mentions?" in call[1] for call in transport.calls)


@pytest.mark.parametrize("query,original,expected", [
    ("needle", "a" * 600 + "NEEDLE" + "z" * 600, "a" * 250 + "NEEDLE" + "z" * 244),
    ("absent", "start-" + "x" * 600, "start-" + "x" * 494),
])
def test_find_reads_original_snippet_and_ignores_server_summaries(query: str, original: str, expected: str) -> None:
    transport = FakeTransport([response({"status": "ok", "result": {"memories": [
        {"uri": ROOT_URI + "public/a.md", "abstract": "abstract-marker", "overview": "overview-marker"}]}}),
        response({"status": "ok", "result": original}), response({"status": "ok", "result": {"matches": []}})])
    memory = OpenVikingMemory(SETTINGS, "fictional-ov-key", transport)
    assert memory.search(query, ["public/"]) == [MemoryHit("public/a.md", expected)]
    assert "content/read?" in transport.calls[1][1]


@pytest.mark.parametrize("bad", ["directory", "missing", "failure", "outside"])
def test_unreadable_or_directory_find_hit_never_uses_summary(bad: str) -> None:
    item = {"uri": ROOT_URI + "public/a.md", "abstract": "summary-must-not-appear"}
    if bad == "directory":
        item["isDir"] = True
    if bad == "outside":
        item["uri"] = ROOT_URI + "runtime/state.json"
    responses = [response({"status": "ok", "result": {"resources": [item]}})]
    if bad in {"missing", "failure"}:
        responses.append(response({}, 404 if bad == "missing" else 500))
    responses.append(response({"status": "ok", "result": {"matches": []}}))
    transport = FakeTransport(responses)
    assert OpenVikingMemory(SETTINGS, "fictional-ov-key", transport).search("example", ["public/"]) == []
    assert not transport.responses


def test_cached_search_preserves_find_order_caps_and_deduplicates(tmp_path: Path) -> None:
    found = [{"uri": ROOT_URI + f"public/z{index}.md", "abstract": "summary"} for index in range(9)]
    transport = FakeTransport([response({"status": "ok", "result": {"memories": found}}),
        *[response({"status": "ok", "result": f"original {index}"}) for index in range(9)],
        response({"status": "ok", "result": {"matches": [
            {"uri": ROOT_URI + "public/z0.md", "content": "duplicate"},
            {"uri": ROOT_URI + "public/a.md", "content": "grep original"}]}})])
    cache = CachedMemory(OpenVikingMemory(SETTINGS, "fictional-ov-key", transport), tmp_path)
    hits = cache.search("query", ["public/"])
    assert [hit.path for hit in hits] == [f"public/z{index}.md" for index in range(8)]
    assert hits[0].text == "original 0"
