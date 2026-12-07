"""Habit manifests, retry journals, model JSON and recall-rule validation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.conftest import NOW
from tests.fakes.dream import ROOT_URI, add_material, build_dream, habit
from vessel.config import InstanceConfig
from vessel.core.dream import DEFAULT_RECALL, DREAM_SYSTEM, read_recall, valid_recall
from vessel.core.state import StateStore
from vessel.types import ChatResult, Json, ToolSpec, Usage

MANIFEST = ROOT_URI + "subconscious/habits.json"
RECALL = ROOT_URI + "subconscious/recall.json"


def path(item: Json) -> str:
    return ROOT_URI + f"subconscious/habits/{item['category']}/{item['id']}.md"


def files_for(items: list[Json]) -> dict[str, str]:
    return {MANIFEST: json.dumps({"version": 1, "items": items}), **{path(item): item["text"] + "\n" for item in items}}


def test_add_update_delete_move_skip_invalid_and_persist_ids(tmp_path: Path, config: InstanceConfig,
                                                          caplog: pytest.LogCaptureFixture) -> None:
    old = [habit(f"h{index:04d}") for index in range(1, 6)]
    output = {
        "add": [{"category": "posting", "strength": 3, "text": "You tend to share pictures."},
                {"category": "../bad", "strength": 3, "text": "skip"},
                {"category": "ok", "strength": True, "text": "skip"}],
        "update": [{"id": "h0001", "category": "schedule", "strength": 4, "text": "You tend to rest early."},
                   {"id": "h0002", "strength": 0}, {"id": "h0003", "strength": -1},
                   {"id": "h0005", "category": "conversation", "strength": 9, "text": "skip"},
                   {"id": "h9999", "category": "conversation", "strength": 2, "text": "skip"}],
        "delete": ["h0004", "missing"],
    }
    run = build_dream(tmp_path, config, files=files_for(old), script=[ChatResult(json.dumps(output), cost_usd=0.1)])
    run.store.data["dream"]["next_habit"] = 6
    add_material(run)
    with caplog.at_level("INFO"):
        run.dreamer.run(NOW)
    items = json.loads(run.transport.files[MANIFEST])["items"]
    assert [item["id"] for item in items] == ["h0001", "h0005", "h0006"]
    assert items[0]["category"] == "schedule" and items[0]["strength"] == 4
    assert run.transport.files[path(items[-1])] == "You tend to share pictures.\n"
    assert all(path(item) not in run.transport.files for item in old[:4])
    assert run.transport.files[path(old[4])] == old[4]["text"] + "\n"
    assert StateStore(tmp_path).data["dream"]["next_habit"] == 7
    assert "habits_added=1 habits_changed=1 habits_deleted=3" in caplog.text
    assert "action=dream_habit_skipped" in caplog.text
    assert run.material.read() == []
    writes = [json.loads(call[3]) for call in run.transport.calls if urlsplit(call[1]).path.endswith("content/write")]
    assert path(old[4]) not in [item["uri"] for item in writes]
    # Each write is immediately followed by a confirming read.
    for index, call in enumerate(run.transport.calls):
        if urlsplit(call[1]).path.endswith("content/write"):
            assert run.transport.calls[index + 1][0] == "GET"
            assert urlsplit(run.transport.calls[index + 1][1]).path.endswith("content/read")
    deletes = [call for call in run.transport.calls if call[0] == "DELETE"]
    assert deletes and all(call[3] is None and "recursive=false" in call[1] for call in deletes)


def test_unchanged_files_are_not_written(tmp_path: Path, config: InstanceConfig) -> None:
    item = habit()
    output = {"update": [item]}
    run = build_dream(tmp_path, config, files=files_for([item]), script=[ChatResult(json.dumps(output), cost_usd=0)])
    add_material(run)
    run.dreamer.run(NOW)
    writes = [json.loads(call[3])["uri"] for call in run.transport.calls if urlsplit(call[1]).path.endswith("content/write")]
    assert writes == [MANIFEST]


def test_habit_ids_grow_beyond_four_digits(tmp_path: Path, config: InstanceConfig) -> None:
    output = {"add": [{"category": "conversation", "text": "You tend to listen.", "strength": 1}]}
    run = build_dream(tmp_path, config, script=[ChatResult(json.dumps(output), cost_usd=0)])
    run.store.data["dream"]["next_habit"] = 10000
    add_material(run)
    run.dreamer.run(NOW)
    assert json.loads(run.transport.files[MANIFEST])["items"][0]["id"] == "h10000"
    assert StateStore(tmp_path).data["dream"]["next_habit"] == 10001


@pytest.mark.parametrize("text", ["not json", "[]", '{"add":{}}', '```json\n{"add":\n```', '{"add":NaN}'])
def test_invalid_json_preserves_material_and_charges_call(tmp_path: Path, config: InstanceConfig, text: str,
                                                        caplog: pytest.LogCaptureFixture) -> None:
    run = build_dream(tmp_path, config, script=[ChatResult(text, cost_usd=0.25)])
    add_material(run)
    before = run.material.path.read_bytes()
    with caplog.at_level("INFO"):
        run.dreamer.run(NOW)
    assert run.material.path.read_bytes() == before
    assert MANIFEST not in run.transport.files
    assert "action=dream_failed step=habits" in caplog.text
    assert run.store.data["maintenance"]["2026-12"][0]["usd"] == "0.25"


def test_fenced_output_and_material_newest_first_and_limit(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config, script=[ChatResult('```json\n{"add": []}\n```', cost_usd=0)])
    add_material(run, "older-marker")
    add_material(run, "newer-marker")
    run.dreamer.config = replace(run.config, dream=replace(run.config.dream, material_limit=310))
    run.dreamer.run(NOW)
    messages, tools, _ = run.provider.calls[0]
    assert tools == []
    assert messages[0]["content"] == DREAM_SYSTEM
    content = json.loads(messages[1]["content"])
    assert len(content["recent_experiences_newest_first"]) == 310
    assert "newer-marker" in content["recent_experiences_newest_first"]
    assert "older-marker" not in content["recent_experiences_newest_first"]
    assert not run.material.read()


@pytest.mark.parametrize("configured_limit", [None, 16384])
def test_dream_uses_own_max_tokens_for_estimate_and_chat(tmp_path: Path, config: InstanceConfig,
                                                      monkeypatch: pytest.MonkeyPatch, configured_limit: int | None) -> None:
    run = build_dream(tmp_path, config)
    settings = replace(run.config, provider={**run.config.provider, "max_tokens": 17})
    if configured_limit is not None:
        settings = replace(settings, dream=replace(settings.dream, max_tokens=configured_limit))
    run.dreamer.config = settings
    estimates: list[int] = []

    def estimate(messages: list[Json], tools: list[ToolSpec], max_tokens: int) -> float:
        assert tools == []
        estimates.append(max_tokens)
        return 0.5

    monkeypatch.setattr(run.provider, "estimate_max_cost", estimate)
    add_material(run)
    run.dreamer.run(NOW)
    expected = 8192 if configured_limit is None else configured_limit
    assert estimates == [expected]
    assert len(run.provider.calls) == 1
    assert run.provider.calls[0][1:] == ([], expected)
    assert run.dreamer.config.provider["max_tokens"] == 17
    assert not run.material.read()


def test_success_discards_snapshot_but_preserves_new_records(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    add_material(run, "used")
    run.provider.before_chat = lambda: add_material(run, "new while dreaming")
    run.dreamer.run(NOW)
    assert [item["seq"] for item in run.material.read()] == [2]
    assert run.material.read()[0]["messages"] == ["new while dreaming"]


def test_unconfirmed_write_keeps_material_and_retries_without_model_call(tmp_path: Path, config: InstanceConfig) -> None:
    output = {"add": [{"category": "posting", "text": "You tend to post pictures.", "strength": 2}]}
    run = build_dream(tmp_path, config, script=[ChatResult(json.dumps(output), cost_usd=0.1)])
    add_material(run)
    run.transport.writes_stick = False
    run.dreamer.run(NOW)
    assert run.material.read() and run.dreamer.journal.exists()
    assert len(run.provider.calls) == 1
    run.transport.writes_stick = True
    run.dreamer.run(NOW)
    assert not run.material.read() and not run.dreamer.journal.exists()
    assert len(run.provider.calls) == 1
    assert json.loads(run.transport.files[MANIFEST])["items"][0]["id"] == "h0001"
    assert StateStore(tmp_path).data["dream"]["next_habit"] == 2
    assert len(run.store.data["maintenance"]["2026-12"]) == 1


@pytest.mark.parametrize("kind", ["new", "omitted", "invalid"])
def test_recall_new_valid_omitted_and_invalid_keep_previous(tmp_path: Path, config: InstanceConfig, kind: str) -> None:
    previous = deepcopy(DEFAULT_RECALL)
    previous["scenes"]["dm"]["resident"] = 7
    output: Json = {"add": []}
    expected = previous
    if kind == "new":
        expected = deepcopy(DEFAULT_RECALL)
        expected["scenes"]["dm"]["resident"] = 1000
        output["recall"] = expected
    elif kind == "invalid":
        output["recall"] = {"version": 1}
    run = build_dream(tmp_path, config, files={RECALL: json.dumps(previous)}, script=[ChatResult(json.dumps(output), cost_usd=0)])
    add_material(run)
    run.dreamer.run(NOW)
    assert read_recall(run.client) == expected
    writes = [json.loads(call[3])["uri"] for call in run.transport.calls if urlsplit(call[1]).path.endswith("content/write")]
    assert (RECALL in writes) is (kind == "new")


def test_initial_recall_fallback_and_validation(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    assert read_recall(run.client) == DEFAULT_RECALL
    run.transport.files[RECALL] = "malformed"
    assert read_recall(run.client) == DEFAULT_RECALL
    invalid = deepcopy(DEFAULT_RECALL)
    invalid["scenes"]["main"]["resident"] = True
    assert not valid_recall(invalid)
    invalid["scenes"]["main"]["resident"] = -1
    assert not valid_recall(invalid)
    invalid["scenes"]["main"]["resident"] = 0
    assert valid_recall(invalid)


def test_habit_cost_uses_vendor_then_token_prices_only_as_maintenance(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config, script=[ChatResult('{"add":[]}', cost_usd=20),
        ChatResult('{"add":[]}', usage=Usage(100, 20, 10, cache_write_tokens=5), cost_source="tokens")])
    prices = {"in_per_mtok": 2, "out_per_mtok": 4, "cached_per_mtok": 1, "cache_write_per_mtok": 3}
    run.dreamer.config = replace(run.config, provider={**run.config.provider, "prices": prices})
    before = deepcopy(run.budget.view(NOW))
    for _ in range(2):
        add_material(run)
        run.dreamer.run(NOW)
    entries = run.store.data["maintenance"]["2026-12"]
    assert [Decimal(item["usd"]) for item in entries] == [Decimal(20), Decimal("0.000305")]
    assert all(item["category"] == "dream_habits" for item in entries)
    assert run.budget.view(NOW) == before
    assert not list(tmp_path.glob("ledger*"))
