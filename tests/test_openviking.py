from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.fakes import FakeMemory
from tests.fakes.images import PNG
from tests.fakes.openviking import OpenVikingTransport
from tests.fakes.transport import FakeTransport, response
from tests.test_providers import FICTIONAL_KEY
from vessel.config import memory_config, resolve_secret
from vessel.http import HttpResponse, TransportError
from vessel.memory.cache import CachedMemory
from vessel.memory.openviking import OpenVikingMemory
from vessel.types import MemoryUnavailable

ROOT_URI = "viking://user/example/memories/example/"


def memory(monkeypatch: pytest.MonkeyPatch, transport: FakeTransport) -> OpenVikingMemory:
    monkeypatch.setenv("EXAMPLE_OV_KEY", FICTIONAL_KEY)
    config = memory_config({"kind": "openviking", "url": "https://ov.example.invalid", "root_uri": ROOT_URI,
                            "api_key_env": "EXAMPLE_OV_KEY"})
    return OpenVikingMemory(config, resolve_secret("EXAMPLE_OV_KEY"), transport)


def test_mapping_and_confirmed_write(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([response({"status": "ok"}), response({"status": "ok", "result": "example text"})])
    backend = memory(monkeypatch, transport)
    assert backend.write("public/a.md", "example text")
    assert transport.calls[0][1] == "https://ov.example.invalid/api/v1/content/write"
    assert transport.calls[0][2] == {"Authorization": "Bearer " + FICTIONAL_KEY, "Content-Type": "application/json"}
    assert transport.body(0) == {"uri": ROOT_URI + "public/a.md", "content": "example text", "mode": "replace", "wait": False,
                                 "processing_mode": "vectors_only"}
    url = urlsplit(transport.calls[1][1])
    assert url.path == "/api/v1/content/read" and parse_qs(url.query) == {"uri": [ROOT_URI + "public/a.md"], "raw": ["true"]}
    assert transport.calls[1][4] == 30


@pytest.mark.parametrize("readback", ["example text", "example text\n"])
@pytest.mark.parametrize("index", [True, False])
def test_write_text_processing_preserves_exact_confirmation(monkeypatch: pytest.MonkeyPatch, index: bool,
                                                          readback: str) -> None:
    transport = FakeTransport([response({"status": "ok"}), response({"status": "ok", "result": readback})])
    assert memory(monkeypatch, transport).write_text(ROOT_URI + "public/a.md", "example text", index=index) is (
        readback == "example text")
    processing = {"processing_mode": "vectors_only"} if index else {"defer_processing": True}
    assert transport.body(0) == {"uri": ROOT_URI + "public/a.md", "content": "example text", "mode": "replace", "wait": False,
                                 **processing}
    assert [call[0] for call in transport.calls] == ["POST", "GET"]
    assert not transport.responses


@pytest.mark.parametrize("identity,directory", [("d0001", "drawings"), ("c0001", "collected")])
def test_upload_drawing_only_processes_vectors(monkeypatch: pytest.MonkeyPatch, identity: str, directory: str) -> None:
    transport = OpenVikingTransport()
    memory(monkeypatch, transport).upload_drawing(identity, PNG, "image/png")
    assert [urlsplit(call[1]).path for call in transport.calls] == [
        "/api/v1/resources/temp_upload", "/api/v1/resources"]
    assert transport.calls[0][2]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert transport.body(1) == {"temp_file_id": "temp-1", "to": ROOT_URI + "media/" + directory + "/" + identity,
                                "wait": False, "processing_mode": "vectors_only"}
    assert transport.images[ROOT_URI + "media/" + directory + "/" + identity + "/" + identity + ".png"] == (PNG, "image/png")


def test_rejected_processing_mode_keeps_cached_write_for_next_flush(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    transport = FakeTransport([response({}, 404), response({"detail": [{"loc": ["body", "processing_mode"]}]}, 422),
        response({}, 404), response({"status": "ok"}), response({"status": "ok", "result": "new"}),
        response({"status": "ok", "result": "new"})])
    cached = CachedMemory(memory(monkeypatch, transport), tmp_path)
    assert cached.write("public/a.md", "new")
    cached.flush()
    restored = CachedMemory(cached.backend, tmp_path)
    assert restored.dirty == ["public/a.md"] and restored.contents == {"public/a.md": "new"}
    assert len(transport.calls) == 2
    restored.retry_dirty()
    assert not restored.dirty and not restored.contents
    assert transport.body(1) == transport.body(3) == {
        "uri": ROOT_URI + "public/a.md", "content": "new", "mode": "replace", "wait": False,
        "processing_mode": "vectors_only"}
    assert not transport.responses


@pytest.mark.parametrize("failure", [response({}, 404), response({}, 500),
                                     response({"status": "ok", "result": "redirect-body"}, 302),
                                     TransportError("TimeoutError"), HttpResponse(200, {}, b"bad"),
                                     response({"status": "ok", "result": {}}), response({"status": "pending", "result": "x"})])
def test_read_missing_is_distinct_from_unavailable(monkeypatch: pytest.MonkeyPatch, failure: object) -> None:
    backend = memory(monkeypatch, FakeTransport([failure]))
    if isinstance(failure, HttpResponse) and failure.status == 404:
        assert backend.read("public/a.md") is None
    else:
        with pytest.raises(MemoryUnavailable) as error:
            backend.read("public/a.md")
        assert FICTIONAL_KEY not in str(error.value)


@pytest.mark.parametrize("first_read", ["old", "new"])
def test_unconfirmed_cache_retry_compares_before_rewrite(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_read: str) -> None:
    replies = [response({}, 404), response({"status": "ok"}), response({"status": "ok", "result": "old"}),
               response({"status": "ok", "result": first_read})]
    if first_read == "old":
        replies += [response({"status": "ok"}), response({"status": "ok", "result": "new"}),
                    response({"status": "ok", "result": "new"})]
    transport = FakeTransport(replies)
    cached = CachedMemory(memory(monkeypatch, transport), tmp_path)
    assert cached.write("public/a.md", "new")
    assert not transport.calls
    cached.flush()
    assert cached.read("public/a.md") == "new" and cached.dirty == ["public/a.md"]
    restored = CachedMemory(cached.backend, tmp_path)
    restored.retry_dirty()
    assert restored.dirty == [] and restored.contents == {}
    assert sum(call[0] == "POST" for call in transport.calls) == (2 if first_read == "old" else 1)
    assert not transport.responses


def test_retry_read_failure_keeps_dirty_without_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    transport = FakeTransport([TransportError("TimeoutError"), response({}, 500)])
    cached = CachedMemory(memory(monkeypatch, transport), tmp_path)
    assert cached.write("public/a.md", "new")
    assert not transport.calls
    cached.flush()
    cached.retry_dirty()
    assert cached.dirty == ["public/a.md"] and len(transport.calls) == 2


@pytest.mark.parametrize("outer", [{"status": "ok"}, {"ok": True}])
def test_list_filters_hidden_outside_and_directory_items(monkeypatch: pytest.MonkeyPatch, outer: dict) -> None:
    items = [{"uri": ROOT_URI + path, "isDir": is_dir} for path, is_dir in [
        ("public/a.md", False), ("public/sub", True), ("public/.abstract.md", False),
        ("public/sub/.hidden/a.md", False), ("public/../private/a.md", False), ("private/a.md", False)]]
    items.append({"uri": "viking://user/example/elsewhere/public/a.md", "isDir": False})
    transport = FakeTransport([response({**outer, "result": items})])
    assert memory(monkeypatch, transport).list("public/") == ["public/a.md"]
    assert parse_qs(urlsplit(transport.calls[0][1]).query) == {"uri": [ROOT_URI + "public/"], "recursive": ["true"], "limit": ["200"]}


def test_search_merges_find_first_deduplicates_limits_and_confines(monkeypatch: pytest.MonkeyPatch) -> None:
    found = [{"uri": ROOT_URI + f"public/a{index}.md", "abstract": "x" * 600} for index in range(10)]
    found += [{"uri": ROOT_URI + "private/a.md", "abstract": "private-marker"},
              {"uri": ROOT_URI + "public/.overview.md", "abstract": "hidden-marker"}]
    transport = FakeTransport([response({"status": "ok", "result": {"memories": found}}),
        *[response({"status": "ok", "result": "original " + "x" * 600}) for _ in range(10)],
        response({"status": "ok", "result": {"matches": [{"uri": ROOT_URI + "public/a0.md", "content": "duplicate"}]}})])
    hits = memory(monkeypatch, transport).search("a.b", ["public/"])
    assert len(hits) == 8 and all(len(hit.text) == 500 for hit in hits)
    assert hits[0].path == "public/a0.md" and "duplicate" not in hits[0].text
    assert transport.body(0) == {"query": "a.b", "limit": 8, "target_uri": ROOT_URI + "public/", "level": [2]}
    assert transport.body(11) == {"uri": ROOT_URI + "public/", "pattern": "a\\.b"}


@pytest.mark.parametrize("collection", ["memories", "resources", "skills"])
def test_search_uri_filters_summary_paths_even_with_level(monkeypatch: pytest.MonkeyPatch, collection: str) -> None:
    root = ROOT_URI + "public/"
    entries = [{"uri": root + path, "score": score} for path, score in [
        (".overview.md", 1), (".abstract.md", 1), ("nested/.overview.md", 1),
        (".hidden/a.md", 1), ("a.md", 0.2), ("b.md", 0.9)]]
    transport = FakeTransport([response({"status": "ok", "result": {collection: entries}})])
    hits = memory(monkeypatch, transport).search_uri("example", root, 8)
    assert [hit["uri"] for hit in hits] == [root + "b.md", root + "a.md"]
    assert transport.body(0) == {"query": "example", "target_uri": root, "limit": 8, "level": [2]}
    assert len(transport.calls) == 1 and not transport.responses


def test_search_filters_summaries_and_directories_from_original_results(monkeypatch: pytest.MonkeyPatch) -> None:
    root = ROOT_URI + "public/"
    hidden = [{"uri": root + path, "content": "hidden marker"} for path in [
        ".overview.md", ".abstract.md", "nested/.overview.md", ".hidden/a.md"]]
    directories = [{"uri": root + "folder", **marker} for marker in [
        {"isDir": True}, {"is_dir": True}, {"type": "directory"}, {"type": "dir"}]]
    directories.append({"uri": root + "folder/"})
    transport = FakeTransport([response({"status": "ok", "result": {"resources": [
        *hidden, *directories, {"uri": root + "a.md", "abstract": "unused summary"}]}}),
        response({"status": "ok", "result": "original text"}),
        response({"status": "ok", "result": {"matches": [*hidden,
            {"uri": root + "b.md", "content": "grep text"}]}})])
    hits = memory(monkeypatch, transport).search("example", ["public/"])
    assert [(hit.path, hit.text) for hit in hits] == [("public/a.md", "original text"), ("public/b.md", "grep text")]
    assert transport.body(0) == {"query": "example", "limit": 8, "target_uri": root, "level": [2]}
    assert transport.body(2) == {"uri": root, "pattern": "example"}
    assert parse_qs(urlsplit(transport.calls[1][1]).query) == {"uri": [root + "a.md"], "raw": ["true"]}
    assert len(transport.calls) == 3 and not transport.responses


def test_search_uri_rejects_unsupported_level_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport([response({"detail": [{"loc": ["body", "level"]}]}, 422)])
    with pytest.raises(MemoryUnavailable):
        memory(monkeypatch, transport).search_uri("example", ROOT_URI + "public/", 8)
    assert len(transport.calls) == 1 and transport.body(0)["level"] == [2]


@pytest.mark.parametrize("fail_all", [False, True])
def test_search_partial_or_total_failure(monkeypatch: pytest.MonkeyPatch, fail_all: bool) -> None:
    transport = FakeTransport([response({}, 500), response({}, 500) if fail_all else
        response({"status": "ok", "result": {"matches": [{"uri": ROOT_URI + "public/a.md", "content": "example"}]}})])
    backend = memory(monkeypatch, transport)
    if fail_all:
        with pytest.raises(MemoryUnavailable):
            backend.search("example", ["public/"])
    else:
        assert backend.search("example", ["public/"])[0].text == "example"


def test_list_failure_and_search_across_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(MemoryUnavailable):
        memory(monkeypatch, FakeTransport([response({}, 500)])).list("public/")
    transport = FakeTransport([response({}, 500), response({"status": "ok", "result": {"matches": [
        {"uri": ROOT_URI + "public/a.md", "content": "grep text"}]}}),
        response({"status": "ok", "result": {"resources": [{"uri": ROOT_URI + "users/x-1000002/a.md", "overview": "find text"}]}}),
        response({"status": "ok", "result": "original find text"}),
        response({}, 500)])
    hits = memory(monkeypatch, transport).search("example", ["public/", "users/x-1000002/"])
    assert [hit.text for hit in hits] == ["original find text", "grep text"]
    assert len(transport.calls) == 5


@pytest.mark.parametrize("method", ["read", "list", "search"])
def test_cached_backend_failure_is_not_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str) -> None:
    backend = FakeMemory()

    def broken(*args: object) -> None:
        raise OSError("fictional failure")

    monkeypatch.setattr(backend, method, broken)
    cached = CachedMemory(backend, tmp_path)
    with pytest.raises(MemoryUnavailable):
        if method == "search":
            cached.search("example", ["public/"])
        else:
            getattr(cached, method)("public/a.md" if method == "read" else "public/")
