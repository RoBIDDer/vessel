"""Store conversation parts and queue personal sessions for later dreams."""

from __future__ import annotations

from datetime import datetime
import json
import logging
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from vessel.core.state import StateStore, atomic_write
from vessel.core.messages import content_text, durable_text
from vessel.core.incoming import media_text
from vessel.memory.openviking import OpenVikingClient
from vessel.types import CaptureKind, Json, SessionRecord, aware

log = logging.getLogger(__name__)


def clean_id(value: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", value.lower())


def session_id(name: str, record: SessionRecord, now: datetime, zone: ZoneInfo) -> str:
    target = "main" if record.kind == "main" else f"{record.platform}-{record.user_id}-{record.kind}"
    return clean_id(f"vessel-{name}-{target}-{aware(now).astimezone(zone):%Y-%m}")


def event_message(event: Json, kind: CaptureKind) -> Json:
    lines: list[str] = []
    for context in (event.get("raw", {}).get("context", []) if kind == "public" else []):
        relation = "Quoting" if context.get("relation") == "quoted" else "In reply to"
        lines.append(f'[{relation} {event["platform"]}:{context["author_id"]}: "{media_text(context["text"][:280], context)}"]')
    lines.append(media_text(event["text"], event.get("raw", {})))
    return {"role": "user", "parts": [{"type": "text", "text": "\n".join(lines)}],
            "peer_id": clean_id(f'{event["platform"]}-{event["author_id"]}-{kind}'), "created_at": event["created_at"]}


def memory_policy(kind: CaptureKind) -> Json:
    policy: Json = {"self": {"enabled": False}, "peer": {"enabled": kind != "main"}}
    if kind != "main":
        policy["memory_types"] = ["profile", "preferences", "entities", "events"]
    return policy


def policy_matches(config: Json, kind: CaptureKind) -> bool:
    policy = config.get("memory_policy")
    if not isinstance(policy, dict):
        return False
    for name, value in (("self", False), ("peer", kind != "main")):
        section = policy.get(name)
        if not isinstance(section, dict) or section.get("enabled") is not value:
            return False
    types = policy.get("memory_types")
    return kind == "main" or (isinstance(types, list) and all(isinstance(item, str) for item in types)
                              and set(types) == set(memory_policy(kind)["memory_types"]))


def capture_messages(messages: list[Json]) -> list[Json]:
    captured: list[Json] = []
    for index, message in enumerate(messages):
        if message["role"] == "user":
            captured.append({"role": "user", "parts": [{"type": "text", "text": content_text(message["content"])}]})
        elif message["role"] == "assistant":
            parts: list[Json] = []
            if message.get("content"):
                parts.append({"type": "text", "text": durable_text(message["content"])})
            following: dict[str, Json] = {}
            for item in messages[index + 1:]:
                if item["role"] != "tool":
                    break
                following[item["tool_call_id"]] = item
            for call in message.get("tool_calls", []):
                output = following.get(call["id"], {}).get("content", json.dumps({"error": True, "data": "Tool was not executed"}))
                try:
                    failed = bool(json.loads(output).get("error"))
                except (ValueError, TypeError, AttributeError):
                    failed = True
                arguments = call["arguments"]
                if (call["name"] in {"image_view", "sticker_save"} and isinstance(arguments, dict)
                        and re.fullmatch(r"x[0-9]+", str(arguments.get("ref", "")))):
                    arguments = {**arguments, "ref": "[image]"}
                parts.append({"type": "tool", "tool_id": call["id"], "tool_name": call["name"],
                              "tool_input": arguments, "tool_status": "error" if failed else "completed",
                              "tool_output": durable_text(output, references=True)})
            captured.append({"role": "assistant", "parts": parts})
    return captured


class SessionCapture:
    def __init__(self, client: OpenVikingClient, store: StateStore, name: str, zone: ZoneInfo) -> None:
        self.client = client
        self.store = store
        self.name = name
        self.zone = zone
        self.path: Path = store.path.parent / "session_outbox.jsonl"
        # Old versions persisted readiness before memory policies were checked.
        self.verified: set[tuple[str, CaptureKind]] = set()

    def _ready(self, identity: str, kind: CaptureKind, now: datetime) -> bool:
        local = now.astimezone(self.zone)
        month = local.year * 12 + local.month - 1
        retained = []
        for item in self.store.data["ov_sessions_ready"]:
            match = re.search(r"-(\d{4})-(\d{2})$", item)
            if match and month - 2 <= int(match[1]) * 12 + int(match[2]) - 1 <= month:
                retained.append(item)
        if self.store.data["ov_sessions_ready"] != retained:
            self.store.data["ov_sessions_ready"] = retained
            self.store.save()
        if identity in retained and (identity, kind) in self.verified:
            return True
        path = "sessions/" + identity
        result = self.client._request("GET", path, {"auto_create": "false"})
        if result.status == 404:
            self.client._decode(self.client._request("POST", "sessions", {
                "session_id": identity, "auto_commit_policy": None, "memory_policy": memory_policy(kind)}))
        else:
            self.client._decode(result)
            self.client._decode(self.client._request("PATCH", path + "/config", {"auto_commit_policy": None}))
        result = self.client._decode(self.client._request("GET", path, {"auto_create": "false"})).get("result")
        config = result.get("config", result) if isinstance(result, dict) else None
        if (not isinstance(config, dict) or "auto_commit_policy" not in config
                or config["auto_commit_policy"] is not None or not policy_matches(config, kind)):
            self.store.data["ov_sessions_ready"] = [item for item in retained if item != identity]
            self.verified.discard((identity, kind))
            self.store.save()
            return False
        if identity not in self.store.data["ov_sessions_ready"]:
            self.store.data["ov_sessions_ready"].append(identity)
        self.verified.add((identity, kind))
        self.store.save()
        return True

    def sync(self, captures: list[SessionRecord], now: datetime) -> None:
        if self.store.dry_run:
            return
        queued: list[Json] = []
        if self.path.exists():
            queued = [json.loads(line) for line in self.path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for item in queued:
            item.setdefault("kind", "main")
        for record in captures:
            identity = session_id(self.name, record, now, self.zone)
            queued.extend({"session_id": identity, "kind": record.kind, "message": message} for message in record.messages)
        if len(queued) > 2000:
            log.info("action=capture_dropped count=%d", len(queued) - 2000)
            queued = queued[-2000:]
        # Persist before sending: a crash may duplicate a batch, but cannot lose it.
        if queued:
            self._save(queued)
        while queued:
            identity = queued[0]["session_id"]
            kind = queued[0]["kind"]
            count = 0
            for item in queued[:100]:
                if item["session_id"] != identity or item["kind"] != kind:
                    break
                count += 1
            try:
                if not self._ready(identity, kind, now):
                    log.info("action=capture_session_mismatch")
                    queued = [item for item in queued if item["session_id"] != identity]
                    self._save(queued)
                    continue
                self.client._decode(self.client._request("POST", f"sessions/{identity}/messages/batch",
                    {"messages": [item["message"] for item in queued[:count]]}))
            except Exception:
                log.info("action=capture_failed")
                return
            if kind in {"public", "dm"}:
                pending = self.store.data["dream"]["pending"]
                if identity not in pending:
                    pending.append(identity)
                    self.store.save()
            queued = queued[count:]
            self._save(queued)

    def _save(self, queued: list[Json]) -> None:
        atomic_write(self.path, "".join(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n" for item in queued))
