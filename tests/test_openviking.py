from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.fakes import FakeMemory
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
    assert transport.body(0) == {"uri": ROOT_URI + "public/a.md", "content": "example text", "mode": "replace", "wait": False}
    url = urlsplit(transport.calls[1][1])
    assert url.path == "/api/v1/content/read" and parse_qs(url.query) == {"uri": [ROOT_URI + "public/a.md"], "raw": ["true"]}
    assert transport.calls[1][4] == 30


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
    assert transport.body(0) == {"query": "a.b", "limit": 8, "target_uri": ROOT_URI + "public/"}
    assert transport.body(11) == {"uri": ROOT_URI + "public/", "pattern": "a\\.b"}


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
