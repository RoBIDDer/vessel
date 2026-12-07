"""Explicit instance/runtime access, separate from model-visible memory paths."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

from vessel.config import ConfigError, InstanceConfig, endpoint, load_config, memory_root
from vessel.core.state import StateStore, atomic_write, initial_state
from vessel.memory.openviking import OpenVikingClient
from vessel.types import Json, MemoryUnavailable, aware

log = logging.getLogger(__name__)
DOCUMENTS = ("soul", "milestones", "persona", "conduct", "updates")
FILES = ("instance.yaml", *(name + ".md" for name in DOCUMENTS))
ENVIRONMENT = ("VESSEL_OV_URL", "VESSEL_OV_API_KEY", "VESSEL_INSTANCE_URI")


def missing_environment() -> list[str]:
    return [name for name in ENVIRONMENT if not os.environ.get(name)]


def environment_settings() -> Json:
    if missing_environment():
        raise ConfigError("Missing environment variables: " + ", ".join(missing_environment()))
    return {"kind": "openviking", "url": endpoint(os.environ["VESSEL_OV_URL"], "VESSEL_OV_URL"),
            "root_uri": memory_root(os.environ["VESSEL_INSTANCE_URI"]), "api_key_env": "VESSEL_OV_API_KEY"}


class LocalInstance:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def config_text(self) -> str:
        return (self.directory / "instance.yaml").read_text(encoding="utf-8")

    def documents(self) -> dict[str, str]:
        return {name: (self.directory / f"{name}.md").read_text(encoding="utf-8")
                for name in DOCUMENTS if (self.directory / f"{name}.md").is_file()}

    def read_runtime(self) -> Json | None:
        return None

    def write_runtime(self, value: Json) -> bool:
        return False


class OpenVikingInstance:
    def __init__(self, client: OpenVikingClient) -> None:
        self.client = client
        self.cached: dict[str, str] = {}

    def config_text(self) -> str:
        text = self.client.read_text(self.client.root_uri + "instance/instance.yaml")
        if text is None:
            raise MemoryUnavailable("Instance configuration is unavailable")
        return text

    def configuration(self) -> InstanceConfig:
        config = load_config(text=self.config_text(), ov_mode=True)
        self.client.timeout = config.memory["timeout_seconds"]
        return replace(config, memory={**config.memory, "url": self.client.url,
                       "root_uri": self.client.root_uri, "api_key_env": "VESSEL_OV_API_KEY"})

    def documents(self) -> dict[str, str]:
        failed = False
        for name in DOCUMENTS:
            try:
                self.cached[name] = self.client.read_text(self.client.root_uri + f"instance/{name}.md") or ""
            except MemoryUnavailable:
                if name not in self.cached:
                    failed = True
        if failed:
            raise MemoryUnavailable("Instance documents are unavailable")
        return dict(self.cached)

    def read_runtime(self) -> Json | None:
        text = self.client.read_text(self.client.root_uri + "runtime/state.json")
        if text is None:
            return None
        try:
            value = json.loads(text)
            if not isinstance(value, dict) or value.get("version") != 1:
                raise ValueError
            return value
        except (ValueError, TypeError):
            raise MemoryUnavailable("State mirror is unavailable") from None

    def write_runtime(self, value: Json) -> bool:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
        return self.client.write_text(self.client.root_uri + "runtime/state.json", text, index=False)

    def import_instance(self, directory: Path, *, force: bool = False) -> list[str]:
        # Validate everything and preflight every destination before the first write.
        load_config(directory, ov_mode=True)
        files = {name: (directory / name).read_text(encoding="utf-8") for name in FILES if (directory / name).is_file()}
        existing = [name for name in files if self.client.read_text(self.client.root_uri + "instance/" + name) is not None]
        if existing and not force:
            return existing
        for name, text in files.items():
            if not self.client.write_text(self.client.root_uri + "instance/" + name, text):
                raise MemoryUnavailable("Instance import was not confirmed")
        return []


class TakenOver(RuntimeError):
    """Another host owns a newer mirror."""


class StateMirror:
    def __init__(self, source: OpenVikingInstance, store: StateStore, config: InstanceConfig) -> None:
        self.source = source
        self.store = store
        self.config = config
        path = store.path.parent / "host_id"
        self.host = path.read_text(encoding="utf-8").strip() if path.exists() else uuid4().hex
        if not path.exists() and not store.dry_run:
            atomic_write(path, self.host + "\n")
        self.last_mirrored: datetime | None = None
        self.last_state: str | None = None

    def start(self, now: datetime, *, takeover: bool = False) -> None:
        remote = self.source.read_runtime()
        if remote:
            foreign_host = remote.get("host") != self.host
            if foreign_host and not remote.get("stopped_at") and remote.get("last_alive"):
                plan = remote.get("schedule")
                due = (aware(datetime.fromisoformat(plan["at"])) if plan else
                       aware(datetime.fromisoformat(remote["last_alive"])) + timedelta(minutes=self.config.heartbeat.minutes))
                if now < due + timedelta(minutes=10) and not takeover:
                    raise RuntimeError("Another host may be running; use --takeover")
            if foreign_host or not self.store.path.exists():
                self.store.data = {**initial_state(), **{key: value for key, value in remote.items()
                                                       if key not in {"host", "mirrored_at"}}}
                if self.store.data["schedule_pending"]:
                    self.store.data.update(schedule=None, schedule_pending=False)
                self.store.save()
            if remote.get("mirrored_at"):
                self.last_mirrored = aware(datetime.fromisoformat(remote["mirrored_at"]))
        if takeover and not self.store.dry_run:
            self.sync(now, force=True)

    def sync(self, now: datetime, *, force: bool = False) -> None:
        if self.store.dry_run:
            return
        try:
            # Read ownership even for unchanged state so a sleeping old host stops.
            remote = self.source.read_runtime()
            if remote and remote.get("host") != self.host and remote.get("mirrored_at"):
                stamp = aware(datetime.fromisoformat(remote["mirrored_at"]))
                if self.last_mirrored is None or stamp > self.last_mirrored:
                    log.info("action=taken_over")
                    raise TakenOver("State mirror taken over")
            content = json.dumps(self.store.data, sort_keys=True, ensure_ascii=False)
            if content == self.last_state and not force:
                return
            value = {**self.store.data, "host": self.host, "mirrored_at": now.isoformat()}
            if not self.source.write_runtime(value):
                raise MemoryUnavailable("State mirror was not confirmed")
            self.last_state = content
            self.last_mirrored = now
        except TakenOver:
            raise
        except Exception:
            log.info("action=mirror_failed")
