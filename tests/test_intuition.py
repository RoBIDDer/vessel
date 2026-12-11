"""Scene selection, personal impressions, cache lifetime and tool isolation."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.conftest import NOW, RuntimeFactory
from tests.fakes.dream import PEERS, ROOT_URI, build_dream, habit
from tests.fakes.openviking import FIND_LIMIT
from vessel.config import InstanceConfig
from vessel.core.budget import render_budget
from vessel.core.dream import DEFAULT_RECALL
from vessel.core.intuition import Intuition
from vessel.core.prompt import INTUITION_NOTE, system_prompt, user_prompt
from vessel.memory.openviking import OpenVikingMemory
from vessel.types import Json, Scope, ToolCall

MANIFEST = ROOT_URI + "subconscious/habits.json"
RECALL = ROOT_URI + "subconscious/recall.json"


def mention(person: str = "1000002", text: str = "football") -> Json:
    return {"platform": "x", "author_id": person, "text": text, "kind": "mention", "is_group": False}


def test_scene_overlay_uses_union_and_larger_counts(tmp_path: Path, config: InstanceConfig) -> None:
    rules = deepcopy(DEFAULT_RECALL)
    rules["scenes"]["main"] = {"categories": ["schedule", "conversation"], "resident": 3, "search": 1}
    rules["scenes"]["main_mentions"] = {"categories": ["conversation", "posting"], "resident": 1, "search": 7}
    run = build_dream(tmp_path, config, files={RECALL: json.dumps(rules)})
    intuition = Intuition(run.client, run.config)
    intuition.render(Scope("main"), [])
    scene = intuition.scene(Scope("main"), [mention()])
    assert scene == {"categories": ["schedule", "conversation", "posting"], "resident": 3, "search": 7, "stickers": 1}
    assert intuition.scene(Scope("dm"), []) == rules["scenes"]["dm"]


def test_habits_strength_recency_scoped_search_and_manifest_authority(tmp_path: Path, config: InstanceConfig) -> None:
    items = [habit("h0001", strength=5, text="You tend to listen."),
             habit("h0002", strength=4, text="You tend to pause.", stamp=(NOW - timedelta(days=1)).isoformat()),
             habit("h0003", strength=4, text="You tend to greet first."),
             habit("h0004", strength=1, text="You tend to ask about football."),
             habit("h0005", category="posting", text="You tend to share images.")]
    rules = deepcopy(DEFAULT_RECALL)
    rules["scenes"]["dm"]["resident"] = 2
    rules["scenes"]["dm"]["search"] = 2
    rules["impressions"] = {"profile": False, "search": 0}
    run = build_dream(tmp_path, config, files={MANIFEST: json.dumps({"version": 1, "items": items}), RECALL: json.dumps(rules)})
    root = ROOT_URI + "subconscious/habits/conversation/"
    run.transport.hits = [{"uri": root + "h9999.md", "score": 0.99},
                          {"uri": root + "h0004.md", "score": 0.9}, {"uri": root + "h0001.md", "score": 0.8},
                          {"uri": ROOT_URI + "subconscious/habits/posting/h0005.md", "score": 1}]
    intuition = Intuition(run.client, run.config)
    text = intuition.render(Scope("dm", "x", "c", "1000002"), [mention(text="f" * 1500)])
    assert text.index(items[0]["text"]) < text.index(items[2]["text"])
    assert items[3]["text"] in text
    assert items[1]["text"] not in text and items[4]["text"] not in text
    searches = [json.loads(call[3]) for call in run.transport.calls if urlsplit(call[1]).path.endswith("search/find")]
    assert len(searches) == 1 and searches[0]["target_uri"] == root
    assert searches[0]["query"] == "f" * 1000
    # Searching finds the indexed file; text still comes from the manifest.
    assert not any("h0004.md" in call[1] for call in run.transport.calls if call[0] == "GET")


def test_no_message_means_no_search_and_empty_intuition_is_empty(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    assert Intuition(run.client, run.config).render(Scope("main"), []) == ""
    assert not any("search/find" in call[1] for call in run.transport.calls)


def test_main_scene_without_mentions_and_cross_category_search_merge(tmp_path: Path, config: InstanceConfig) -> None:
    items = [habit("h0001", category="schedule", text="You tend to sleep early."),
             habit("h0002", category="spending", text="You tend to save money."),
             habit("h0003", category="posting", text="You tend to post pictures.")]
    rules = deepcopy(DEFAULT_RECALL)
    rules["scenes"]["main"] = {"categories": ["schedule", "spending"], "resident": 1, "search": 0}
    rules["scenes"]["main_mentions"] = {"categories": ["posting"], "resident": 0, "search": 1}
    run = build_dream(tmp_path, config, files={MANIFEST: json.dumps({"version": 1, "items": items}), RECALL: json.dumps(rules)})
    intuition = Intuition(run.client, run.config)
    plain = intuition.render(Scope("main"), [])
    assert items[0]["text"] in plain and items[1]["text"] in plain and items[2]["text"] not in plain
    rules["scenes"]["main"]["resident"] = 0
    run.transport.files[RECALL] = json.dumps(rules)
    run.transport.hits = [{"uri": ROOT_URI + "subconscious/habits/schedule/h0001.md", "score": 0.2},
                          {"uri": ROOT_URI + "subconscious/habits/spending/h0002.md", "score": 0.7},
                          {"uri": ROOT_URI + "subconscious/habits/posting/h0003.md", "score": 0.9}]
    text = Intuition(run.client, run.config).render(Scope("main"), [mention()])
    assert items[2]["text"] in text and items[0]["text"] not in text and items[1]["text"] not in text


def test_profiles_both_sources_scores_whole_bodies_owner_and_per_wake_cache(tmp_path: Path, config: InstanceConfig) -> None:
    public = PEERS + "x-1000001-public/memories/"
    private = PEERS + "x-1000001-dm/memories/"
    files = {public + "profile.md": "public\n profile", private + "profile.md": "private\t profile",
             public + "events/a.md": "public result", private + "events/b.md": "private\n" + "body " * 300}
    rules = deepcopy(DEFAULT_RECALL)
    rules["impressions"]["search"] = 1
    run = build_dream(tmp_path, config, files={**files, RECALL: json.dumps(rules)})
    run.transport.hits = [{"uri": public + "events/a.md", "score": 0.3}, {"uri": private + "events/b.md", "score": 0.9}]
    intuition = Intuition(run.client, run.config)
    text = intuition.render(Scope("main"), [mention("1000001"), mention("1000001")])
    assert "About x:1000001 (owner) (from public interactions): public profile" in text
    assert "About x:1000001 (owner) (from private chats): private profile" in text
    assert "private " + "body " * 299 + "body" in text
    assert "public result" not in text
    count = len(run.transport.calls)
    again = intuition.render(Scope("dm", "x", "c", "1000001", True), [mention("1000001", "changed")])
    assert again == text
    # No more profile reads, impression searches or manifest/rule reads.
    assert len(run.transport.calls) == count
    Intuition(run.client, run.config).render(Scope("main"), [mention("1000001")])
    assert len(run.transport.calls) > count


def test_private_conversation_person_and_owner_name(tmp_path: Path, config: InstanceConfig) -> None:
    root = PEERS + "x-1000001-dm/memories/"
    run = build_dream(tmp_path, replace(config, owner_name="Example Owner"), files={root + "profile.md": "likes football"})
    text = Intuition(run.client, run.config).render(Scope("dm", "x", "c", "1000001", True), [])
    assert "About x:1000001 (owner: Example Owner) (from private chats): likes football" in text


def test_profile_off_and_hidden_files_skipped_in_directory_hits(tmp_path: Path, config: InstanceConfig) -> None:
    root = PEERS + "x-1000002-dm/memories/"
    rules = deepcopy(DEFAULT_RECALL)
    rules["impressions"] = {"profile": False, "search": 5}
    run = build_dream(tmp_path, config, files={root + "profile.md": "profile-marker", root + "events/.overview.md": "hidden-marker",
        root + "events/nested/a.md": "real impression", RECALL: json.dumps(rules)})
    run.transport.hits = [{"uri": root + "events/", "isDir": True, "score": 0.9}]
    text = Intuition(run.client, run.config).render(Scope("main"), [mention()])
    assert "real impression" in text
    assert "hidden-marker" not in text and "profile-marker" not in text
    assert not any("profile.md" in call[1] or ".overview.md" in call[1] for call in run.transport.calls)
    listings = [parse_qs(urlsplit(call[1]).query) for call in run.transport.calls if "fs/ls" in call[1]]
    assert len(listings) == 2 and all(query["recursive"] == ["false"] for query in listings)


def test_missing_and_failed_reads_or_searches_are_omitted(tmp_path: Path, config: InstanceConfig,
                                                       caplog: pytest.LogCaptureFixture) -> None:
    run = build_dream(tmp_path, config)
    run.transport.unavailable.add(MANIFEST)
    run.transport.unavailable.add(PEERS + "x-1000002-public/memories/profile.md")
    run.transport.failures[("POST", "search/find")] = 10
    with caplog.at_level("INFO"):
        text = Intuition(run.client, run.config).render(Scope("main"), [mention()])
    assert text == ""
    assert "action=intuition_unavailable" in caplog.text


def test_invalid_user_root_skips_peers(tmp_path: Path, config: InstanceConfig,
                                     caplog: pytest.LogCaptureFixture) -> None:
    run = build_dream(tmp_path, config)
    run.client.root_uri = "viking://resources/example/"
    with caplog.at_level("INFO"):
        assert Intuition(run.client, run.config).render(Scope("main"), [mention()]) == ""
    assert caplog.text.count("reason=invalid_user_root") == 1
    assert not any("peers" in call[1] for call in run.transport.calls)


def test_search_limit_and_scoreless_order(tmp_path: Path, config: InstanceConfig,
                                        caplog: pytest.LogCaptureFixture) -> None:
    run = build_dream(tmp_path, config)
    root = ROOT_URI + "subconscious/habits/conversation/"
    run.transport.hits = [{"uri": root + "h0002.md"}, {"uri": root + "h0001.md"}]
    with caplog.at_level("INFO"):
        hits = run.client.search_uri("example", root, FIND_LIMIT + 1)
    assert [hit["uri"] for hit in hits] == [root + "h0002.md", root + "h0001.md"]
    assert run.client.search_uri("example", root, FIND_LIMIT + 1) == hits
    searches = [json.loads(call[3]) for call in run.transport.calls if call[1].endswith("search/find")]
    assert searches == [{"query": "example", "target_uri": root, "limit": count, "level": [2]}
                        for count in (FIND_LIMIT + 1, FIND_LIMIT, FIND_LIMIT)]
    assert "action=intuition_search_limited" in caplog.text


@pytest.mark.parametrize("prefix", ["subconscious/", "peers/", "../peers/", PEERS])
@pytest.mark.parametrize("tool", ["memory_read", "memory_search", "memory_list", "memory_write"])
def test_memory_tools_cannot_access_subconscious(runtime: RuntimeFactory, tool: str, prefix: str) -> None:
    run = runtime()
    args = {"path": prefix + "profile.md", "text": "overwrite"} if tool == "memory_write" else (
        {"path": prefix + "profile.md"} if tool == "memory_read" else
        {"query": "example", "prefixes": [prefix]} if tool == "memory_search" else {"prefix": prefix})
    with pytest.raises((ValueError, PermissionError)):
        run.engine.sessions._core(ToolCall("blocked", tool, args), Scope("main"), [], NOW)
    assert not run.backend.writes


def test_absolute_internal_api_does_not_change_model_memory_path_limits(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    memory = OpenVikingMemory({"url": "https://ov.example.invalid", "root_uri": ROOT_URI}, "fictional-key", run.transport)
    with pytest.raises((ValueError, PermissionError)):
        memory.read("subconscious/habits.json")
    with pytest.raises((ValueError, PermissionError)):
        memory.search("example", ["peers/"])
    with pytest.raises((ValueError, PermissionError)):
        memory.list("subconscious/")


def test_stable_system_user_placement_and_budget_excludes_maintenance(tmp_path: Path, config: InstanceConfig) -> None:
    run = build_dream(tmp_path, config)
    scope = Scope("main")
    system = system_prompt({}, scope, run.config)
    before = run.budget.view(NOW)
    args = (scope, NOW, config.zone, before, {"public/example.md": "memory"}, [], [], [], [], [])
    plain = user_prompt(*args, config=run.config)
    feelings = user_prompt(*args, config=run.config, intuition="## Intuition\nfeeling-marker")
    assert system_prompt({}, scope, run.config) == system
    assert INTUITION_NOTE in system
    assert "## Intuition" not in plain
    assert feelings.index("## Memory") < feelings.index("## Intuition") < feelings.index("## New mentions")
    assert "feeling-marker" not in user_prompt(*args, config=run.config, intuition="## Intuition\nfeeling-marker", memory_paths_only=True)
    run.budget.record_maintenance("dream_habits", 100, NOW)
    assert run.budget.view(NOW) == before
    assert "dream" not in render_budget(run.budget.view(NOW))
    assert "## Intuition holds" not in system_prompt({}, scope, config)
