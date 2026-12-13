"""Select subconscious context once per wake, without exposing memory tools."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import logging
import re
from typing import Callable

from vessel.config import InstanceConfig
from vessel.core.dream import DEFAULT_RECALL, read_habits, read_recall
from vessel.core.drawings import DrawingStore
from vessel.core.prompt import who
from vessel.interfaces import DreamMemory
from vessel.memory.openviking import ranked, visible_uri
from vessel.types import Json, Scope

log = logging.getLogger(__name__)
INTRODUCTION = "Vague feelings from your subconscious. They may be wrong; follow them or not."


class Intuition:
    def __init__(self, client: DreamMemory, config: InstanceConfig, *,
                 drawings: Callable[[], DrawingStore | None] | None = None) -> None:
        self.client = client
        self.config = config
        self.drawings = drawings
        match = re.match(r"^(viking://user/[A-Za-z0-9_.-]+/)", client.root_uri)
        self.peer_root = match[1] + "peers/" if match else None
        if self.peer_root is None:
            log.info("action=intuition_unavailable reason=invalid_user_root")
        self.reset()

    def reset(self) -> None:
        self.habits: Json = {"version": 1, "items": []}
        self.recall = deepcopy(DEFAULT_RECALL)
        self.loaded = False
        self.people: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def _load(self) -> None:
        if self.loaded:
            return
        self.loaded = True
        try:
            self.habits = read_habits(self.client)
        except Exception:
            log.info("action=intuition_unavailable part=habits")
        try:
            self.recall = read_recall(self.client)
        except Exception:
            log.info("action=intuition_unavailable part=recall")

    def scene(self, scope: Scope, events: list[Json]) -> Json:
        names = ["dm"] if scope.kind == "dm" else ["main"]
        if scope.kind == "main" and any(event["kind"] == "mention" for event in events):
            names.append("main_mentions")
        rules = [self.recall["scenes"][name] for name in names]
        return {"categories": list(dict.fromkeys(category for rule in rules for category in rule["categories"])),
                "resident": max(rule["resident"] for rule in rules), "search": max(rule["search"] for rule in rules),
                "stickers": max(rule.get("stickers", DEFAULT_RECALL["scenes"][name]["stickers"]) for name, rule in zip(names, rules))}

    def _stickers(self, query: str, count: int) -> list[str]:
        if not query.strip() or not count or self.drawings is None:
            return []
        try:
            store = self.drawings()
            if store is None:
                return []
            root = self.client.root_uri + "media/cards/"
            items = store.match_cards(self.client.search_uri(query, root, count), root, count)
            return [f"- A sticker comes to mind: {item['name']} — use when {item['card']['use_when']}" for item in items]
        except Exception:
            log.info("action=intuition_stickers_failed")
            return []

    def _search(self, query: str, root: str, count: int) -> list[Json]:
        if not query.strip() or not count:
            return []
        try:
            return self.client.search_uri(query, root, count)
        except Exception:
            log.info("action=intuition_unavailable part=search")
            return []

    def _habits(self, scene: Json, query: str) -> list[str]:
        selected: dict[str, Json] = {}
        eligible = [item for item in self.habits["items"] if item["category"] in scene["categories"]]
        for category in scene["categories"]:
            items = [item for item in eligible if item["category"] == category]
            items.sort(key=lambda item: (item["strength"], datetime.fromisoformat(item["updated_at"]),
                                        datetime.fromisoformat(item["created_at"]), item["id"]), reverse=True)
            for item in items[:scene["resident"]]:
                selected[item["id"]] = item
        by_path = {self.client.root_uri + f"subconscious/habits/{item['category']}/{item['id']}.md": item for item in eligible}
        found: list[Json] = []
        for category in scene["categories"]:
            if not any(item["category"] == category for item in eligible):
                continue
            root = self.client.root_uri + f"subconscious/habits/{category}/"
            found.extend(self._search(query, root, scene["search"]))
        extra: set[str] = set()
        for hit in ranked(found):
            item = by_path.get(hit.get("uri"))
            if item is None or item["id"] in selected or item["id"] in extra:
                continue
            if len(extra) >= scene["search"]:
                break
            extra.add(item["id"])
            selected[item["id"]] = item
        return [item["text"] for item in selected.values()]

    def _read(self, uri: str) -> str | None:
        try:
            text = self.client.read_text(uri)
            return " ".join(text.split()) if text else None
        except Exception:
            log.info("action=intuition_unavailable part=impressions")
            return None

    def _files(self, hit: Json, root: str, visited: set[str]) -> list[Json]:
        uri = hit.get("uri")
        if not visible_uri(uri, root) or uri in visited:
            return []
        visited.add(uri)
        if hit.get("isDir") is True or hit.get("is_dir") is True or hit.get("type") in {"directory", "dir"} or uri.endswith("/"):
            try:
                result: list[Json] = []
                for child in self.client.list_uri(uri):
                    result.extend(self._files({**child, "score": hit.get("score")}, root, visited))
                return result
            except Exception:
                log.info("action=intuition_unavailable part=listing")
                return []
        return [hit] if uri != root + "profile.md" else []

    def _person(self, platform: str, identity: str, query: str) -> list[tuple[str, str]]:
        key = (platform, identity)
        if key in self.people:
            return self.people[key]
        self.people[key] = result = []
        if self.peer_root is None:
            return result
        rule = self.recall["impressions"]
        found: list[Json] = []
        for kind, label in (("public", "from public interactions"), ("dm", "from private chats")):
            root = self.peer_root + f"{platform}-{identity}-{kind}/memories/"
            if rule["profile"]:
                profile = self._read(root + "profile.md")
                if profile:
                    result.append((label, profile))
            for hit in self._search(query, root, rule["search"]):
                for item in self._files(hit, root, set()):
                    found.append({**item, "source": label})
        selected: set[str] = set()
        for hit in ranked(found):
            if len(selected) >= rule["search"]:
                break
            if hit["uri"] in selected:
                continue
            body = self._read(hit["uri"])
            if body:
                selected.add(hit["uri"])
                result.append((hit["source"], body))
        return result

    def render(self, scope: Scope, events: list[Json]) -> str:
        if scope.kind == "group":
            return ""
        self._load()
        query = "\n".join(event["text"] for event in events)[:1000]
        scene = self.scene(scope, events)
        lines = ["- " + text for text in self._habits(scene, query)]
        lines.extend(self._stickers(query, scene["stickers"]))
        people: dict[tuple[str, str], list[str]] = {}
        if scope.kind == "dm":
            people[(scope.platform, scope.user_id)] = [event["text"] for event in events]
        else:
            for event in events:
                if event["kind"] == "mention" and not event.get("is_group"):
                    people.setdefault((event["platform"], event["author_id"]), []).append(event["text"])
        for (platform, identity), messages in people.items():
            for source, body in self._person(platform, identity, "\n".join(messages)[:1000]):
                lines.append(f"About {who(platform, identity, self.config)} ({source}): {body}")
        return "## Intuition\n" + INTRODUCTION + "\n" + "\n".join(lines) if lines else ""
