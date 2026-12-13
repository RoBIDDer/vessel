"""Offline intervals and acknowledged software, maintainer and tool updates."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING

from vessel import __version__
from vessel.config import InstanceConfig
from vessel.core.state import StateStore
from vessel.types import Json, Scope, ToolSpec, aware

if TYPE_CHECKING:
    from vessel.core.session import SessionRunner

log = logging.getLogger(__name__)


def entries(text: str, pattern: str) -> list[tuple[str, str]]:
    matches = list(re.finditer(pattern, text, re.MULTILINE))
    return [(match.group(0), text[match.start():matches[index + 1].start() if index + 1 < len(matches) else len(text)].strip())
            for index, match in enumerate(matches)]


def maintainer_entries(text: str) -> list[tuple[str, str]]:
    return entries(text, r"^## \d{4}-\d{2}-\d{2}[^\n]*")


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def software_updates(text: str, seen: str, current: str = __version__) -> list[str]:
    selected = [(heading[3:].strip(), body) for heading, body in entries(text, r"^## [0-9]+(?:\.[0-9]+)*[ \t]*$")]
    return [body for version, body in sorted(selected, key=lambda entry: version_key(entry[0]))
            if version_key(seen) < version_key(version) <= version_key(current)]


def record_start(store: StateStore, now: datetime, minutes: float) -> None:
    state = store.data
    beginning = state.get("stopped_at")
    certain = beginning is not None
    if not beginning and state.get("last_alive"):
        alive = aware(datetime.fromisoformat(state["last_alive"]))
        plan = state.get("schedule")
        due = aware(datetime.fromisoformat(plan["at"])) if plan else alive + timedelta(minutes=minutes)
        if now > due + timedelta(minutes=5):
            beginning = state["last_alive"]
    if beginning:
        state["offline"] = [*state.get("offline", []), {"from": beginning, "to": now.isoformat(), "certain": certain}][-5:]
    state["stopped_at"] = None
    store.save()


class Lifecycle:
    def __init__(self, config: InstanceConfig, store: StateStore, sessions: SessionRunner,
                 updates_path: Path | None = None) -> None:
        self.config = config
        self.store = store
        self.sessions = sessions
        self.updates_path = updates_path if updates_path is not None else Path(__file__).resolve().parents[2] / "UPDATES.md"
        self.started = False
        self.baseline: Json = {}
        self.specs: dict[str, dict[str, ToolSpec]] = {}
        for kind in ("main", "dm"):
            scopes = [Scope("main")] if kind == "main" else [Scope("dm", name) for name in sessions.adapters]
            if kind == "dm":
                scopes.extend(Scope("group", name) for name in sessions.group_adapters())
            merged = {spec.name: spec for scope in scopes for spec in sessions.tools(scope)[0]}
            # Core DM tools exist even when no platform is enabled.
            if not scopes:
                merged = {spec.name: spec for spec in sessions.tools(Scope("dm"))[0]}
            self.specs[kind] = merged
            self.baseline[kind] = {name: spec.price_usd for name, spec in merged.items()}
        self.shown_titles: list[str] = []

    def start(self, now: datetime) -> None:
        if not self.started:
            record_start(self.store, now, self.config.heartbeat.minutes)
            self.started = True

    def notice(self, documents: dict[str, str]) -> str:
        state = self.store.data
        notes = maintainer_entries(documents.get("updates", ""))
        if not state.get("seen_version"):
            state.update(seen_version=__version__, tool_baseline=deepcopy(self.baseline),
                         updates_seen=[title for title, _ in notes])
            self.store.save()
        unseen = [(title, text) for title, text in notes if title not in state["updates_seen"]]
        self.shown_titles = [title for title, _ in unseen]
        sections: list[str] = []
        for interval in state["offline"]:
            start = aware(datetime.fromisoformat(interval["from"])).astimezone(self.config.zone)
            end = aware(datetime.fromisoformat(interval["to"])).astimezone(self.config.zone)
            minutes = max(0, int((end.timestamp() - start.timestamp()) // 60))
            duration = f"{minutes // 60} h {minutes % 60} min"
            if interval["certain"]:
                sections.append(f"Offline from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} ({duration}).")
            else:
                sections.append(f"Offline: last activity at {start:%Y-%m-%d %H:%M}, exact time unknown; back at {end:%Y-%m-%d %H:%M} ({duration} since last activity).")
        if state["offline"]:
            sections.append("Reason: see the maintainer notes below." if unseen else "No reason was recorded.")
        if unseen:
            sections.append("### Maintainer notes\n" + "\n\n".join(re.sub(r"^## ", "#### ", text, flags=re.MULTILINE) for _, text in unseen))
        try:
            updates = software_updates(self.updates_path.read_text(encoding="utf-8"), state["seen_version"])
        except OSError:
            log.info("action=software_updates_unavailable")
            updates = []
        if updates:
            sections.append(f"### Software updates ({state['seen_version']} → {__version__})\n" +
                            "\n\n".join(re.sub(r"^## ", "#### ", text, flags=re.MULTILINE) for text in updates))
        changes: list[str] = []
        for kind, current in self.baseline.items():
            old = state["tool_baseline"].get(kind, {})
            for name, price in current.items():
                if name not in old:
                    spec = self.specs[kind][name]
                    suffix = f" Price: {price} USD." if price is not None else ""
                    changes.append(f"New ({kind}): {name} — {spec.description}{suffix}")
                elif old[name] is not None and price is not None and old[name] != price:
                    changes.append(f"Price changed ({kind}): {name}: {old[name]} → {price} USD.")
            changes += [f"Removed ({kind}): {name}" for name in old if name not in current]
        if changes:
            sections.append("### Tool changes\n" + "\n".join(changes))
        return "\n\n".join(sections)

    def acknowledge(self) -> None:
        state = self.store.data
        state.update(seen_version=__version__, tool_baseline=deepcopy(self.baseline), offline=[])
        state["updates_seen"] = list(dict.fromkeys([*state["updates_seen"], *self.shown_titles]))
        self.store.save()
